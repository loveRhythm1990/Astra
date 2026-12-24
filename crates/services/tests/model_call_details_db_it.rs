//! Live MatrixOne tests for per-invocation model records.
//!
//! A Server model invocation reaches `agent_events`, its 1:1
//! `agent_model_call_details` row and one `agent_model_attempts` row per
//! physical request through the turn buffer and the ingestion worker; the
//! next tool round's terminals link to that invocation.
//!
//! ```text
//! ASTRA_TEST_DB_IT=1 cargo test -p astra-services --test model_call_details_db_it -- --ignored
//! ```

use astra_services::auth::session::{DatabaseSessionService, SessionService};
use astra_services::event_ingestion::{
    EventIngestionWorker, IngestionConfig, ModelAttemptDetail, ModelCallStatus,
    ModelInvocationRecord, ModelToolCall, ModelUsage,
};
use astra_services::session_journal::{
    LlmRoundRecord, ToolCallDisposition, ToolCallRecord, TurnEventBuffer,
};
use astra_turn_types::InferencePurpose;
use sqlx::Row;
use uuid::Uuid;

mod common;

struct Owner {
    user_id: String,
    session_id: String,
    run_id: String,
}

impl Owner {
    async fn create(pool: &sqlx::MySqlPool, label: &str) -> Self {
        let id = Uuid::new_v4().simple().to_string();
        let owner = Self {
            user_id: format!("{label}-{id}"),
            session_id: format!("session-{id}"),
            run_id: format!("run-{id}"),
        };
        sqlx::query(
            "INSERT INTO agent_sessions (session_id, user_id, title, status, event_count) \
             VALUES (?, ?, 'model-call-details-test', 'active', 0)",
        )
        .bind(&owner.session_id)
        .bind(&owner.user_id)
        .execute(pool)
        .await
        .expect("insert session root");
        sqlx::query(
            "INSERT INTO agent_runs (user_id, session_id, run_id, root_run_id, ancestor_path, status) \
             VALUES (?, ?, ?, ?, ?, 'running')",
        )
        .bind(&owner.user_id)
        .bind(&owner.session_id)
        .bind(&owner.run_id)
        .bind(&owner.run_id)
        .bind(&owner.run_id)
        .execute(pool)
        .await
        .expect("insert run root");
        owner
    }

    /// Record invocations, then a tool round, on one buffer bound after the
    /// invocations were recorded, and drain the worker.
    async fn ingest(
        &self,
        pool: &sqlx::MySqlPool,
        trace_bodies: bool,
        invocations: Vec<ModelInvocationRecord>,
        tool_calls: Vec<ToolCallRecord>,
    ) {
        let config = IngestionConfig {
            trace_bodies,
            flush_interval_secs: 300,
            ..Default::default()
        };
        let (sender, shutdown, _stats, handle) = EventIngestionWorker::spawn(pool.clone(), config);
        let mut buffer = TurnEventBuffer::begin_turn(Some(&self.session_id), 1);
        for invocation in invocations {
            buffer.record_model_invocation(invocation);
        }
        // A late binding still owns invocations recorded before it.
        buffer
            .bind_trace_ingestion(&self.user_id, &self.session_id, 1, sender.clone(), false)
            .expect("bind trace ingestion");
        if !tool_calls.is_empty() {
            let mut round = LlmRoundRecord::new(InferencePurpose::PrimaryAgent);
            round.run_id = Some(self.run_id.clone());
            round.tool_calls_returned = tool_calls.len() as u32;
            round.tool_calls = Some(tool_calls);
            buffer.record_llm_round(round);
        }
        shutdown.signal();
        sender.shutdown();
        handle.await.expect("drain ingestion worker");
    }

    fn invocation(
        &self,
        logical_attempt: u32,
        attempts: Vec<ModelAttemptDetail>,
    ) -> ModelInvocationRecord {
        ModelInvocationRecord {
            run_id: Some(self.run_id.clone()),
            turn: Some(1),
            round: 0,
            operation_id: "agent_turn".into(),
            logical_attempt,
            purpose: "primary_agent".into(),
            model: "qwen3".into(),
            provider: "openai".into(),
            status: ModelCallStatus::Succeeded,
            finish_reason: Some("tool_calls".into()),
            effective_finish_reason: None,
            error_kind: None,
            error_message: None,
            usage: ModelUsage {
                input_tokens: Some(120),
                cache_read_tokens: None,
                cache_creation_tokens: None,
                output_tokens: Some(8),
            },
            provider_response_id: Some("resp-2".into()),
            ttft_ms: Some(40),
            duration_ms: 1_250,
            tool_calls: vec![ModelToolCall {
                provider_tool_call_id: Some("call_search_1".into()),
                name: "search".into(),
            }],
            output_text: Some(String::new()),
            attempts,
            created_at: "2026-12-25T00:00:00Z".into(),
        }
    }

    async fn count(&self, pool: &sqlx::MySqlPool, table: &str) -> i64 {
        sqlx::query_scalar(sqlx::AssertSqlSafe(format!(
            "SELECT COUNT(*) FROM {table} WHERE user_id = ? AND session_id = ?"
        )))
        .bind(&self.user_id)
        .bind(&self.session_id)
        .fetch_one(pool)
        .await
        .expect("count owner rows")
    }
}

fn attempt(
    index: u32,
    status: &str,
    error_kind: Option<&str>,
    usage: ModelUsage,
) -> ModelAttemptDetail {
    ModelAttemptDetail {
        attempt_index: index,
        request_id: format!("request-{index}"),
        protocol: "openai_compatible".into(),
        request_hash: "0".repeat(64),
        wire_bytes: 2_048,
        dispatch_started: true,
        status: Some(status.into()),
        error_kind: error_kind.map(str::to_owned),
        error_message: error_kind.map(|_| "provider 429".to_owned()),
        usage,
        provider_response_id: (status == "succeeded").then(|| "resp-2".to_owned()),
        started_at: Some(chrono::Utc::now()),
        ended_at: Some(chrono::Utc::now()),
    }
}

/// A rate-limited first request, then a successful one.
fn retried_attempts() -> Vec<ModelAttemptDetail> {
    vec![
        attempt(0, "failed", Some("rate_limit"), ModelUsage::default()),
        attempt(
            1,
            "succeeded",
            None,
            ModelUsage {
                input_tokens: Some(120),
                cache_read_tokens: None,
                cache_creation_tokens: None,
                output_tokens: Some(8),
            },
        ),
    ]
}

fn tool_call() -> ToolCallRecord {
    ToolCallRecord {
        tool_call_id: Some("canonical-search-1".into()),
        provider_tool_call_id: Some("call_search_1".into()),
        name: "search".into(),
        ok: true,
        disposition: Some(ToolCallDisposition::Executed),
        args_full: Some(r#"{"q":"x"}"#.into()),
        result_full: Some("[]".into()),
        round: Some(0),
        ..Default::default()
    }
}

async fn delete_session(shared: &astra_core::SharedPool, owner: &Owner) {
    DatabaseSessionService::new(astra_core::MatrixOneSettings::from_env())
        .with_pool(shared.clone())
        .delete_session(owner.session_id.clone(), owner.user_id.clone())
        .await
        .expect("hard delete session");
}

#[tokio::test]
#[ignore = "ASTRA_TEST_DB_IT=1 and live MatrixOne"]
async fn an_invocation_keeps_each_attempt_and_its_tool_calls_link_to_it() {
    let shared = common::setup_pool().await;
    let pool = shared.get().clone();
    let owner = Owner::create(&pool, "model-details").await;

    owner
        .ingest(
            &pool,
            true,
            vec![owner.invocation(0, retried_attempts())],
            vec![tool_call()],
        )
        .await;

    let invocation = sqlx::query(
        "SELECT e.event_id, e.event_type, e.run_id, e.llm_model_used, e.token_input, \
                d.status, d.finish_reason, d.usage_status, d.input_tokens, d.output_tokens, \
                d.cache_read_tokens, d.attempt_count, d.failed_attempt_count, \
                d.first_attempt_error_kind, d.last_attempt_error_kind, d.tool_call_count, \
                d.tool_calls, d.output_text, d.output_status, d.output_bytes, d.ttft_ms, \
                d.duration_ms, d.provider_response_id \
         FROM agent_events e JOIN agent_model_call_details d \
           ON d.user_id = e.user_id AND d.session_id = e.session_id AND d.event_id = e.event_id \
         WHERE e.user_id = ? AND e.session_id = ?",
    )
    .bind(&owner.user_id)
    .bind(&owner.session_id)
    .fetch_one(&pool)
    .await
    .expect("one model invocation with its detail");
    let invocation_id: String = invocation.get("event_id");
    assert_eq!(
        invocation.get::<String, _>("event_type"),
        "model_invocation"
    );
    assert_eq!(invocation.get::<String, _>("run_id"), owner.run_id);
    assert_eq!(invocation.get::<String, _>("llm_model_used"), "qwen3");
    assert_eq!(
        invocation.get::<Option<i64>, _>("token_input"),
        None,
        "usage lives only in the detail"
    );
    assert_eq!(invocation.get::<String, _>("status"), "succeeded");
    assert_eq!(invocation.get::<String, _>("finish_reason"), "tool_calls");
    assert_eq!(
        invocation.get::<String, _>("usage_status"),
        "provider_partial"
    );
    assert_eq!(invocation.get::<i64, _>("input_tokens"), 120);
    assert_eq!(invocation.get::<i64, _>("output_tokens"), 8);
    assert_eq!(invocation.get::<Option<i64>, _>("cache_read_tokens"), None);
    assert_eq!(invocation.get::<i32, _>("attempt_count"), 2);
    assert_eq!(invocation.get::<i32, _>("failed_attempt_count"), 1);
    assert_eq!(
        invocation.get::<String, _>("first_attempt_error_kind"),
        "rate_limit"
    );
    assert_eq!(
        invocation.get::<String, _>("last_attempt_error_kind"),
        "rate_limit"
    );
    assert_eq!(invocation.get::<i32, _>("tool_call_count"), 1);
    let tool_calls: serde_json::Value =
        serde_json::from_str(&invocation.get::<String, _>("tool_calls")).unwrap();
    assert_eq!(tool_calls[0]["provider_tool_call_id"], "call_search_1");
    assert_eq!(tool_calls[0]["name"], "search");
    // A tool-only response has an empty, but recorded, text.
    assert_eq!(
        invocation.get::<Option<String>, _>("output_text"),
        Some(String::new())
    );
    assert_eq!(invocation.get::<String, _>("output_status"), "available");
    assert_eq!(invocation.get::<i64, _>("output_bytes"), 0);
    assert_eq!(invocation.get::<i64, _>("ttft_ms"), 40);
    assert_eq!(invocation.get::<i64, _>("duration_ms"), 1_250);
    assert_eq!(
        invocation.get::<String, _>("provider_response_id"),
        "resp-2"
    );

    let attempts = sqlx::query(
        "SELECT attempt_index, status, error_kind, error_message, usage_status, input_tokens, \
                provider_response_id, started_at, ended_at, dispatch_started \
         FROM agent_model_attempts WHERE user_id = ? AND invocation_event_id = ? \
         ORDER BY attempt_index",
    )
    .bind(&owner.user_id)
    .bind(&invocation_id)
    .fetch_all(&pool)
    .await
    .expect("load attempts");
    assert_eq!(attempts.len(), 2);
    assert_eq!(attempts[0].get::<String, _>("status"), "failed");
    assert_eq!(attempts[0].get::<String, _>("error_kind"), "rate_limit");
    assert_eq!(
        attempts[0].get::<String, _>("error_message"),
        "provider 429"
    );
    assert_eq!(attempts[0].get::<String, _>("usage_status"), "unavailable");
    assert_eq!(attempts[0].get::<Option<i64>, _>("input_tokens"), None);
    assert_eq!(attempts[1].get::<String, _>("status"), "succeeded");
    assert_eq!(attempts[1].get::<i64, _>("input_tokens"), 120);
    assert_eq!(
        attempts[1].get::<String, _>("provider_response_id"),
        "resp-2"
    );
    assert!(
        attempts[1]
            .get::<Option<chrono::NaiveDateTime>, _>("started_at")
            .is_some()
    );
    assert!(attempts[1].get::<bool, _>("dispatch_started"));

    let parent: String = sqlx::query_scalar(
        "SELECT parent_event_id FROM agent_events \
         WHERE user_id = ? AND session_id = ? AND event_type = 'tool_call_completed'",
    )
    .bind(&owner.user_id)
    .bind(&owner.session_id)
    .fetch_one(&pool)
    .await
    .expect("tool terminal parent");
    assert_eq!(
        parent, invocation_id,
        "the tool call links to the invocation that requested it"
    );

    delete_session(&shared, &owner).await;
    assert_eq!(owner.count(&pool, "agent_model_call_details").await, 0);
    assert_eq!(owner.count(&pool, "agent_model_attempts").await, 0);
}

#[tokio::test]
#[ignore = "ASTRA_TEST_DB_IT=1 and live MatrixOne"]
async fn a_replayed_invocation_adds_nothing_and_a_new_logical_attempt_is_separate() {
    let shared = common::setup_pool().await;
    let pool = shared.get().clone();
    let owner = Owner::create(&pool, "model-details-replay").await;

    let first = owner.invocation(0, retried_attempts());
    owner
        .ingest(&pool, true, vec![first.clone()], Vec::new())
        .await;
    owner.ingest(&pool, true, vec![first], Vec::new()).await;
    assert_eq!(owner.count(&pool, "agent_model_call_details").await, 1);
    assert_eq!(owner.count(&pool, "agent_model_attempts").await, 2);

    // An output-cap continuation is another logical request in the round.
    owner
        .ingest(
            &pool,
            true,
            vec![owner.invocation(1, retried_attempts())],
            Vec::new(),
        )
        .await;
    assert_eq!(owner.count(&pool, "agent_model_call_details").await, 2);
    assert_eq!(owner.count(&pool, "agent_model_attempts").await, 4);
    delete_session(&shared, &owner).await;
}

#[tokio::test]
#[ignore = "ASTRA_TEST_DB_IT=1 and live MatrixOne"]
async fn bodies_are_disabled_by_default_and_expire_after_the_window() {
    let shared = common::setup_pool().await;
    let pool = shared.get().clone();
    let disabled = Owner::create(&pool, "model-details-disabled").await;
    let mut failed = disabled.invocation(0, retried_attempts());
    failed.status = ModelCallStatus::Failed;
    failed.error_kind = Some("rate_limit".into());
    failed.error_message = Some("provider 429".into());
    failed.output_text = Some("partial answer".into());
    disabled
        .ingest(
            &pool,
            IngestionConfig::default().trace_bodies,
            vec![failed],
            Vec::new(),
        )
        .await;
    let row = sqlx::query(
        "SELECT output_text, output_status, output_bytes, error_kind, error_message, body_captured_at \
         FROM agent_model_call_details WHERE user_id = ? AND session_id = ?",
    )
    .bind(&disabled.user_id)
    .bind(&disabled.session_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(row.get::<Option<String>, _>("output_text"), None);
    assert_eq!(row.get::<String, _>("output_status"), "disabled");
    assert_eq!(row.get::<i64, _>("output_bytes"), 14);
    assert_eq!(row.get::<String, _>("error_kind"), "rate_limit");
    assert_eq!(row.get::<Option<String>, _>("error_message"), None);
    assert!(
        row.get::<Option<chrono::NaiveDateTime>, _>("body_captured_at")
            .is_none()
    );
    let attempt_error: Option<String> = sqlx::query_scalar(
        "SELECT error_message FROM agent_model_attempts \
         WHERE user_id = ? AND session_id = ? AND attempt_index = 0",
    )
    .bind(&disabled.user_id)
    .bind(&disabled.session_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(attempt_error, None);

    let old = Owner::create(&pool, "model-details-old").await;
    let mut answered = old.invocation(0, retried_attempts());
    answered.output_text = Some("final answer".into());
    old.ingest(&pool, true, vec![answered], Vec::new()).await;
    for table in ["agent_model_call_details", "agent_model_attempts"] {
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "UPDATE {table} SET body_captured_at = DATE_SUB(body_captured_at, INTERVAL 16 DAY) \
             WHERE user_id = ? AND session_id = ? AND body_captured_at IS NOT NULL"
        )))
        .bind(&old.user_id)
        .bind(&old.session_id)
        .execute(&pool)
        .await
        .unwrap();
    }
    // Other suites share the database; clear every due row, then inspect ours.
    while astra_services::storage::expire_agent_model_call_bodies(&pool, 15, 1_000)
        .await
        .unwrap()
        >= 1_000
    {}
    let row = sqlx::query(
        "SELECT output_text, output_status, output_bytes, status, input_tokens \
         FROM agent_model_call_details WHERE user_id = ? AND session_id = ?",
    )
    .bind(&old.user_id)
    .bind(&old.session_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(row.get::<Option<String>, _>("output_text"), None);
    assert_eq!(row.get::<String, _>("output_status"), "expired");
    assert_eq!(row.get::<i64, _>("output_bytes"), 12);
    assert_eq!(row.get::<String, _>("status"), "succeeded");
    assert_eq!(row.get::<i64, _>("input_tokens"), 120);
    let attempt_error: Option<String> = sqlx::query_scalar(
        "SELECT error_message FROM agent_model_attempts \
         WHERE user_id = ? AND session_id = ? AND attempt_index = 0",
    )
    .bind(&old.user_id)
    .bind(&old.session_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(attempt_error, None);

    delete_session(&shared, &disabled).await;
    delete_session(&shared, &old).await;
}
