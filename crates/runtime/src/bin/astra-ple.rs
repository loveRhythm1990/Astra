//! PLE execution host for Astra's shared agentic loop.

use std::collections::HashSet;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::num::NonZeroUsize;
use std::os::unix::fs::OpenOptionsExt;
use std::sync::Arc;
use std::time::{Duration, Instant};

use astra_core::{ClassifiedError, ErrorKind};
use astra_pipeline::step_recorder::StepRecorder;
use astra_runtime::turn::agentic_loop::finalization::run_agentic_loop_with_host;
use astra_runtime::turn::agentic_loop::host::{
    AdmittedToolCallOutcome, AgenticLoopHost, AgenticLoopOutcome, AgenticLoopState, HostTurnResult,
    TurnPhaseReceipt,
};
use astra_runtime_env::{
    ApprovalPolicy, CredentialPolicy, ExecutorBinding, FilesystemPolicy, IsolationIntent,
    NetworkPolicy, PolicyIntent, RunBinding, RuntimeBinding, RuntimeEnvironmentAdvertisement,
    RuntimeInteractionChannel, RuntimeIsolationBackend, RuntimeLaunchDriver, RuntimePlatform,
    RuntimeSessionManager, RuntimeStatus, ToolRegistry, ToolTransportKind, WorkspaceAuthority,
    WorkspaceBinding,
};
use astra_thin_client::ThinClient;
use astra_turn_core::chat_turn_heuristics::AgenticTurnBudget;
use astra_turn_core::chat_turn_sse_dispatch::ChatTurnSseAccum;
use astra_turn_core::headless_tool_body_preview::HeadlessStderrStyle;
use astra_turn_core::sse_stream_host::EdgeToolExecResult;
use astra_turn_types::InferencePurpose;
use async_trait::async_trait;
use reqwest::{Client, StatusCode, Url};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio_util::sync::CancellationToken;

const TOOL_NAME: &str = "bash";

#[derive(Deserialize)]
struct Task {
    instruction: String,
    workdir: String,
    session: String,
    budget_sec: u64,
}

struct Trace {
    file: Option<File>,
    started: Instant,
    sequence: u64,
    redactions: Vec<String>,
    failed: bool,
}

impl Trace {
    fn open(redactions: Vec<String>) -> io::Result<Self> {
        let file = std::env::var_os("ASTRA_PLE_TRACE_FILE")
            .map(|path| {
                OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(path)
            })
            .transpose()?;
        Ok(Self {
            file,
            started: Instant::now(),
            sequence: 0,
            redactions,
            failed: false,
        })
    }

    fn record(&mut self, kind: &str, data: impl FnOnce() -> Value) {
        let Some(file) = self.file.as_mut() else {
            return;
        };
        if self.failed {
            return;
        }
        self.sequence += 1;
        let mut line = json!({
            "seq": self.sequence,
            "elapsed_ms": self.started.elapsed().as_millis(),
            "event": kind,
            "data": data(),
        })
        .to_string();
        for value in &self.redactions {
            if !value.is_empty() {
                let encoded = Value::String(value.clone()).to_string();
                line = line.replace(&encoded[1..encoded.len() - 1], "[redacted]");
            }
        }
        line.push('\n');
        self.failed = file.write_all(line.as_bytes()).is_err();
        if self.failed {
            eprintln!("Astra PLE trace write failed");
        }
    }
}

struct PleHost {
    model: String,
    api_key: String,
    completion_url: String,
    relay_exec: Url,
    inference: Client,
    relay: Client,
    tool_names: HashSet<String>,
    tool_result_fields: Map<String, Value>,
    cancellation: CancellationToken,
    trace: Trace,
    model_attempts: u64,
}

#[async_trait]
impl AgenticLoopHost for PleHost {
    async fn execute_turn(
        &mut self,
        state: &mut AgenticLoopState,
    ) -> Result<HostTurnResult, ClassifiedError> {
        self.model_attempts += 1;
        let attempt = self.model_attempts;
        let round = state.current_round_index;
        let cancellation = self.cancellation.clone();
        let inference = self.complete(
            &state.messages,
            state.hooks.completion_settlement.text_only,
            round,
            attempt,
        );
        let result = tokio::select! {
            biased;
            _ = cancellation.cancelled() => {
                Err(ClassifiedError::new(ErrorKind::Cancelled, "PLE run cancelled"))
            }
            result = inference => result,
        };
        if let Err(error) = &result {
            self.trace.record(
                "model_error",
                || json!({"round": round, "attempt": attempt, "kind": format!("{:?}", error.kind)}),
            );
        }
        result
    }

    async fn handle_admitted_tool_calls(
        &mut self,
        state: &AgenticLoopState,
        tool_calls: &[Value],
    ) -> AdmittedToolCallOutcome {
        let mut results = Vec::new();
        for call in tool_calls {
            if self.cancellation.is_cancelled() {
                break;
            }
            let (Some(id), Some(tool)) = (call["id"].as_str(), call["function"]["name"].as_str())
            else {
                continue;
            };
            let args: Value = call["function"]["arguments"]
                .as_str()
                .and_then(|args| serde_json::from_str(args).ok())
                .unwrap_or(Value::Null);
            let started = Instant::now();
            let round = state.current_round_index;
            self.trace.record(
                "tool_call",
                || json!({"round": round, "id": id, "tool": tool, "arguments": args}),
            );
            let reply = tokio::select! {
                biased;
                _ = self.cancellation.cancelled() => None,
                reply = self.execute_tool(tool, &args) => Some(reply),
            };
            let Some(reply) = reply else {
                self.trace.record(
                    "tool_cancelled",
                    || json!({"round": round, "id": id, "tool": tool}),
                );
                break;
            };
            let duration_ms = started.elapsed().as_millis() as u64;
            self.trace.record("tool_result", || {
                json!({"round": round, "id": id, "tool": tool, "duration_ms": duration_ms, "result": reply})
            });
            let completed = reply["ok"].as_bool().unwrap_or(true)
                && reply["exit_code"].as_i64() == Some(0)
                && reply["timed_out"].as_bool() != Some(true);
            results.push(EdgeToolExecResult {
                work_attribution: None,
                execution_completion: None,
                request_id: id.to_owned(),
                tool: tool.to_owned(),
                args,
                output: reply.to_string(),
                tool_result_fields: Some(self.tool_result_fields.clone()),
                status: if completed { "completed" } else { "failed" }.into(),
                duration_ms,
            });
        }
        results.into()
    }

    fn on_turn_phase(&mut self, receipt: TurnPhaseReceipt) {
        self.trace.record("astra_phase", || {
            json!({
                "phase": receipt.phase.as_str(),
                "round": receipt.round_index,
                "attempt": receipt.attempt_index,
                "duration_ms": receipt.duration_ms,
                "outcome": receipt.outcome.as_str()
            })
        });
    }

    fn emit_headless_line(&mut self, _style: HeadlessStderrStyle, _line: String) {}

    fn is_quiet(&self) -> bool {
        true
    }

    fn valid_tool_names(&self) -> &HashSet<String> {
        &self.tool_names
    }
}

impl PleHost {
    async fn complete(
        &mut self,
        messages: &[Value],
        text_only: bool,
        round: u32,
        attempt: u64,
    ) -> Result<HostTurnResult, ClassifiedError> {
        let mut body = json!({
            "model": self.model, "messages": messages, "stream": false,
            "temperature": 0, "max_tokens": 4096
        });
        if !text_only {
            body["tools"] = json!([{
                "type": "function",
                "function": {
                    "name": TOOL_NAME,
                    "description": "Run a shell command in the isolated PLE task workspace.",
                    "parameters": {
                        "type": "object",
                        "properties": {"command": {"type": "string"}},
                        "required": ["command"],
                        "additionalProperties": false
                    }
                }
            }]);
        }

        self.trace.record(
            "model_request",
            || json!({"round": round, "attempt": attempt, "payload": body}),
        );
        let response = self
            .inference
            .post(&self.completion_url)
            .bearer_auth(&self.api_key)
            .json(&body)
            .send()
            .await
            .map_err(|error| {
                let kind = if error.is_timeout() {
                    ErrorKind::ProviderDeadline
                } else {
                    ErrorKind::Network
                };
                ClassifiedError::new(kind, "Model connection failed")
            })?;
        let status = response.status();
        if !status.is_success() {
            let kind = match status {
                StatusCode::UNAUTHORIZED => ErrorKind::Auth,
                StatusCode::FORBIDDEN => ErrorKind::ProviderForbidden,
                StatusCode::TOO_MANY_REQUESTS => ErrorKind::RateLimit,
                status if status.is_server_error() => ErrorKind::ServerError,
                _ => ErrorKind::InvalidRequest,
            };
            return Err(ClassifiedError::new(
                kind,
                format!("Model HTTP status {status}"),
            ));
        }
        let body: Value = response.json().await.map_err(|_| {
            ClassifiedError::new(ErrorKind::ContractViolation, "Invalid model response JSON")
        })?;
        let usage = &body["usage"];
        let prompt_tokens = usage["prompt_tokens"].as_u64().unwrap_or(0);
        let completion_tokens = usage["completion_tokens"].as_u64().unwrap_or(0);
        let cache_read_tokens = usage["prompt_tokens_details"]["cached_tokens"]
            .as_u64()
            .unwrap_or(0);
        if usage.is_object() {
            emit(&json!({
                "type": "usage", "input_tokens": prompt_tokens,
                "output_tokens": completion_tokens, "cache_read_tokens": cache_read_tokens
            }))
            .map_err(|_| {
                ClassifiedError::new(ErrorKind::ContractViolation, "Cannot report model usage")
            })?;
        }
        let choice = &body["choices"][0];
        let answer = &choice["message"];
        self.trace.record("model_response", || {
            json!({"round": round, "attempt": attempt, "message": answer,
                   "finish_reason": choice["finish_reason"], "usage": usage})
        });
        if !answer.is_object() {
            return Err(ClassifiedError::new(
                ErrorKind::ContractViolation,
                "Model response lacks a message",
            ));
        }
        let tool_calls = answer["tool_calls"].as_array().cloned().unwrap_or_default();
        Ok(HostTurnResult {
            accum: ChatTurnSseAccum {
                full_text: answer["content"].as_str().unwrap_or_default().to_string(),
                reasoning_content: answer["reasoning_content"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
                has_tool_calls: !tool_calls.is_empty(),
                tool_calls,
                finish_reason: choice["finish_reason"].as_str().map(ToOwned::to_owned),
                prompt_tokens,
                completion_tokens,
                cache_read_tokens,
                has_usage: usage.is_object(),
                ..Default::default()
            },
            ttft_ms: None,
            error_kind: None,
        })
    }

    async fn execute_tool(&self, tool: &str, args: &Value) -> Value {
        let Some(command) = args["command"].as_str().filter(|s| !s.contains('\0')) else {
            return json!({"ok": false, "error": "Expected a valid shell command"});
        };
        if !self.tool_names.contains(tool) {
            return json!({"ok": false, "error": "Tool is unavailable in this task"});
        }
        let response = self
            .relay
            .post(self.relay_exec.clone())
            .json(&json!({"command": command}))
            .send()
            .await;
        if let Ok(response) = response
            && let Ok(reply) = response.json::<Value>().await
        {
            if reply["error"].as_str() == Some("cancelled") {
                self.cancellation.cancel();
            }
            return reply;
        }
        json!({"ok": false, "error": "Task relay failed; command effects are unknown"})
    }
}

fn emit(message: &Value) -> io::Result<()> {
    let mut stdout = io::stdout().lock();
    serde_json::to_writer(&mut stdout, message)?;
    stdout.write_all(b"\n")?;
    stdout.flush()
}

fn task_binding(task: &Task) -> RunBinding {
    let mut workspace =
        WorkspaceBinding::cloud_workspace(&task.workdir, WorkspaceAuthority::ReadWrite);
    workspace.display_name = "PLE task container".into();
    workspace.persistent = false;
    let mut executor = ExecutorBinding::orchestrator_managed("ple-evaluator");
    executor.transport = ToolTransportKind::GatewayRelay;
    executor.display_name = "PLE task relay".into();
    let runtime = RuntimeBinding {
        session_manager: RuntimeSessionManager::ProviderManaged,
        isolation_backend: RuntimeIsolationBackend::OciRuntime,
        launch_driver: RuntimeLaunchDriver::Docker,
        runtime_id: task.session.clone(),
        display_name: "PLE task container".into(),
        status: RuntimeStatus::Ready,
        ephemeral: true,
        supports_long_sessions: false,
        platform: RuntimePlatform::Linux,
        interaction_channels: vec![RuntimeInteractionChannel::Exec],
    };
    let policy = PolicyIntent {
        isolation: IsolationIntent::Container,
        filesystem: FilesystemPolicy::ReadWriteWorkspace,
        network: NetworkPolicy::Disabled,
        credentials: CredentialPolicy::Disabled,
        approval: ApprovalPolicy::Never,
        ..PolicyIntent::cloud_control_plane()
    }
    .with_allowed_tools([TOOL_NAME]);
    RunBinding::resolve(
        workspace,
        executor,
        runtime,
        policy,
        &ToolRegistry::builtins(),
    )
}

async fn run() -> Result<(), Box<dyn std::error::Error>> {
    let mut raw = String::new();
    io::stdin()
        .take(16 * 1024 * 1024)
        .read_to_string(&mut raw)?;
    let task: Task = serde_json::from_str(&raw)?;
    let binding = task_binding(&task);
    if !binding.tool_surface.contains(TOOL_NAME) {
        return Err("Astra could not admit Bash through the PLE task binding".into());
    }
    let tool_names = binding.tool_surface.tool_names.iter().cloned().collect();
    let tool_result_fields = Map::from_iter([(
        "runtime_environment_advertisement".into(),
        serde_json::to_value(RuntimeEnvironmentAdvertisement::new(binding))?,
    )]);
    let model = std::env::var("MODEL_NAME")?;
    let api_key = std::env::var("MODEL_API_KEY")?;
    let model_base_url = std::env::var("MODEL_BASE_URL")?;
    let relay = std::env::var("TASK_RELAY_URL")?;
    let relay_url = Url::parse(&relay)?;
    if relay_url.scheme() != "http" || relay_url.host_str() != Some("127.0.0.1") {
        return Err("Task relay must be bound to IPv4 localhost".into());
    }
    let relay_exec = Url::parse(&format!("{}/exec", relay.trim_end_matches('/')))?;
    let mut trace = Trace::open(vec![
        api_key.clone(),
        model_base_url.clone(),
        relay,
        relay_url.path().trim_matches('/').to_string(),
    ])?;
    trace.record("task_started", || {
        json!({"session": task.session, "workdir": task.workdir,
               "instruction": task.instruction, "budget_sec": task.budget_sec})
    });
    let cancellation = CancellationToken::new();
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let cancel_on_signal = cancellation.clone();
    let deadline = Duration::from_secs(task.budget_sec);
    let deadline_watcher = tokio::spawn(async move {
        tokio::select! {
            _ = terminate.recv() => {}
            _ = tokio::time::sleep(deadline) => {}
        }
        cancel_on_signal.cancel();
    });
    let mut host = PleHost {
        model: model.clone(),
        api_key,
        completion_url: astra_core::model_wire::endpoint_url(&model_base_url, "chat/completions"),
        relay_exec,
        inference: Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(240))
            .build()?,
        relay: Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(130))
            .build()?,
        tool_names,
        tool_result_fields,
        cancellation: cancellation.clone(),
        trace,
        model_attempts: 0,
    };

    let mut state = AgenticLoopState::fresh(
        StepRecorder::new("ple", &task.session, &task.session),
        AgenticTurnBudget::new(40, NonZeroUsize::new(40)),
        Default::default(),
        Some(&model),
        InferencePurpose::PrimaryAgent,
        // The shared state carries a ThinClient. This Host owns model and tool
        // transport. Port 1 has no Astra service in the PLE isolation.
        ThinClient::new("http://127.0.0.1:1", None)?,
    );
    state.cancellation.token = Some(Arc::new(cancellation));
    state.message = task.instruction.clone();
    state.user_intent = task.instruction.clone();
    state.messages = vec![
        json!({
            "role": "system",
            "content": format!(
                "Solve the engineering task in the provided, isolated filesystem. \
                Bash runs in the task container starting at {}. Read the task's \
                project files, use scripts for calculations, and create every requested \
                deliverable at its specified path. Validate the saved files before \
                summarizing. State any incomplete work accurately in the final message.",
                task.workdir,
            )
        }),
        json!({"role": "user", "content": task.instruction}),
    ];
    let outcome = run_agentic_loop_with_host(&mut host, &mut state).await;
    deadline_watcher.abort();
    host.trace.record("task_finished", || {
        let status = match &outcome {
            Ok(AgenticLoopOutcome::Completed) => "completed".into(),
            Ok(AgenticLoopOutcome::Cancelled) => "cancelled".into(),
            Ok(AgenticLoopOutcome::Delegated) => "delegated".into(),
            Ok(AgenticLoopOutcome::ControlRejected(_)) => "control_rejected".into(),
            Ok(AgenticLoopOutcome::Error(_)) => "error".into(),
            Ok(AgenticLoopOutcome::Waiting(_)) => "waiting".into(),
            Err(error) => format!("error:{:?}", error.kind),
        };
        json!({"status": status, "final_text": state.final_text, "model_attempts": host.model_attempts})
    });
    if host.trace.failed {
        return Err("Astra PLE trace write failed".into());
    }
    match outcome {
        Ok(AgenticLoopOutcome::Completed) if !state.final_text.trim().is_empty() => {
            emit(&json!({"type": "final", "text": state.final_text}))?;
        }
        Ok(AgenticLoopOutcome::Cancelled) => {
            emit(
                &json!({"type": "final", "text": "Stopped at the time limit. Grade any completed task deliverables."}),
            )?;
        }
        Ok(_) => return Err("Astra did not produce a final response".into()),
        Err(error) => return Err(format!("Astra loop failed ({:?})", error.kind).into()),
    }
    Ok(())
}

#[tokio::main]
async fn main() {
    if let Err(error) = run().await {
        // Do not print request bodies, model output, or relay/model URLs.
        let message = error.to_string();
        if message.starts_with("Astra ") {
            eprintln!("{message}");
        } else {
            eprintln!("Could not initialize the Astra PLE host");
        }
        std::process::exit(1);
    }
}
