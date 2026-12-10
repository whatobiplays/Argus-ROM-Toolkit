#![cfg(feature = "observer-v1")]

use argus_infrastructure::sqlite::ObserverCancellationHandle;
use argus_infrastructure::sqlite::observer_v1::{
    ObserverV1DecodedOperation, ObserverV1RequestDecodeError, ObserverV1RequestMetadata,
    ObserverV1RequestOperation, correlate_observer_request_v1, decode_observer_cancellation_v1,
    decode_observer_request_v1, serialize_observer_request_v1_bounded,
};
use serde_json::json;

#[cfg(feature = "observer-measurement")]
use argus_application::{OperationContext, OperationName, SubsystemName, TraceId};
#[cfg(feature = "observer-measurement")]
use argus_infrastructure::sqlite::{
    ObserverMeasurementFixtureProfile, ObserverV1ResourceLimits, SqliteDatabaseExecutor,
    SqliteObserverV1Queries,
};
#[cfg(feature = "observer-measurement")]
use std::collections::BTreeSet;
#[cfg(feature = "observer-measurement")]
use tempfile::tempdir;

fn encode_json(value: &serde_json::Value) -> Vec<u8> {
    serde_json::to_vec(value).expect("test request JSON is serializable")
}

#[test]
fn production_feature_exposes_the_closed_observer_request_serializer() {
    let cancellation = ObserverCancellationHandle::new();
    let encoded = serialize_observer_request_v1_bounded(
        ObserverV1RequestMetadata {
            request_id: "00000000000000000000000000000001",
            connection_id: "00000000000000000000000000000002",
            attempt_id: "00000000000000000000000000000003",
            remaining_budget_ms: 2_000,
        },
        ObserverV1RequestOperation::Readiness,
        1_024,
        &cancellation,
    )
    .expect("the production ObserverV1 feature exposes bounded request encoding");

    assert!(
        encoded
            .windows(b"argus.product-observer".len())
            .any(|window| window == b"argus.product-observer")
    );
    assert!(
        encoded
            .windows(b"00000000000000000000000000000001".len())
            .any(|window| window == b"00000000000000000000000000000001")
    );
}

#[test]
fn production_feature_decodes_the_closed_bounded_request_contract() {
    let body = encode_json(&json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "remaining_budget_ms": 2_000,
        "operation": {
            "kind": "AllActiveLibraryMembership",
            "prior_game_ids": [
                "00000000000000000000000000000004",
                "00000000000000000000000000000005"
            ]
        }
    }));

    let decoded =
        decode_observer_request_v1(&body).expect("a complete canonical request must be accepted");

    assert_eq!(decoded.metadata().remaining_budget_ms, 2_000);
    assert_eq!(
        decoded.decoded_operation(),
        &ObserverV1DecodedOperation::AllActiveLibraryMembership {
            prior_game_ids: vec![
                "00000000000000000000000000000004".to_owned(),
                "00000000000000000000000000000005".to_owned(),
            ],
        }
    );
}

#[test]
fn production_feature_rejects_malformed_and_unsupported_requests() {
    let mut request = json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "remaining_budget_ms": 2_000,
        "operation": { "kind": "Readiness" }
    });

    request["protocol_version"] = json!(2);
    assert_eq!(
        decode_observer_request_v1(&encode_json(&request)),
        Err(ObserverV1RequestDecodeError::UnsupportedVersion)
    );

    request["protocol_version"] = json!(1);
    request["operation"]["kind"] = json!("FutureOperation");
    assert_eq!(
        decode_observer_request_v1(&encode_json(&request)),
        Err(ObserverV1RequestDecodeError::UnsupportedOperation)
    );

    request["operation"] = json!({ "kind": "Readiness", "unexpected": true });
    assert_eq!(
        decode_observer_request_v1(&encode_json(&request)),
        Err(ObserverV1RequestDecodeError::MalformedRequest)
    );

    request["operation"] = json!({ "kind": "Readiness" });
    request["remaining_budget_ms"] = json!(0);
    assert_eq!(
        decode_observer_request_v1(&encode_json(&request)),
        Err(ObserverV1RequestDecodeError::MalformedRequest)
    );

    let oversized = vec![b' '; 16_385];
    assert_eq!(
        decode_observer_request_v1(&oversized),
        Err(ObserverV1RequestDecodeError::ResourceLimitExceeded)
    );
}

#[test]
fn production_feature_rejects_invalid_and_ambiguous_request_identities() {
    let base = json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "remaining_budget_ms": 2_000,
        "operation": { "kind": "GetJob", "job_run_id": "00000000000000000000000000000004" }
    });

    let mut duplicate_identity = base.clone();
    duplicate_identity["connection_id"] = duplicate_identity["request_id"].clone();
    assert_eq!(
        decode_observer_request_v1(&encode_json(&duplicate_identity)),
        Err(ObserverV1RequestDecodeError::MalformedRequest)
    );

    let mut invalid_job = base;
    invalid_job["operation"]["job_run_id"] = json!("not-a-canonical-id");
    assert_eq!(
        decode_observer_request_v1(&encode_json(&invalid_job)),
        Err(ObserverV1RequestDecodeError::MalformedRequest)
    );
}

#[test]
fn production_feature_bounds_prior_id_inputs_and_rejects_duplicates() {
    let ids = (0..257)
        .map(|index| format!("{index:032x}"))
        .collect::<Vec<_>>();
    let request = json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "remaining_budget_ms": 2_000,
        "operation": { "kind": "AllActiveLibraryMembership", "prior_game_ids": ids }
    });
    assert_eq!(
        decode_observer_request_v1(&encode_json(&request)),
        Err(ObserverV1RequestDecodeError::ResourceLimitExceeded)
    );

    let duplicate = json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "remaining_budget_ms": 2_000,
        "operation": {
            "kind": "AllActiveLibraryMembership",
            "prior_game_ids": [
                "00000000000000000000000000000004",
                "00000000000000000000000000000004"
            ]
        }
    });
    assert_eq!(
        decode_observer_request_v1(&encode_json(&duplicate)),
        Err(ObserverV1RequestDecodeError::MalformedRequest)
    );
}

#[cfg(feature = "observer-measurement")]
fn observer_context(operation: &str) -> OperationContext {
    OperationContext::new(
        TraceId::try_from(76_u128).expect("trace"),
        SubsystemName::try_from("observer_v1_production").expect("subsystem"),
        OperationName::try_from(operation).expect("operation"),
    )
}

#[cfg(feature = "observer-measurement")]
#[test]
fn production_query_resolves_256_found_prior_ids_outside_membership_and_enforces_limits() {
    let directory = tempdir().expect("temporary directory");
    let database_path = directory.path().join("library.sqlite3");
    let executor =
        SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
            .expect("database opens");
    let profile = ObserverMeasurementFixtureProfile::lookup_fanout_test();
    let limits = ObserverV1ResourceLimits::new(2 * 1024 * 1024, 8, 64, 256, 16);
    let queries = SqliteObserverV1Queries::new(executor.clone(), limits);
    let fixture = queries
        .prepare_deterministic_fixture(observer_context("prepare_lookup_fanout"), profile)
        .expect("existing deterministic fixture generator creates the fixture");
    let verified = queries
        .validate_deterministic_fixture(observer_context("verify_lookup_fanout"), profile)
        .expect("existing fixture verifier accepts the generated fixture");
    assert_eq!(verified.manifest, fixture.manifest);
    assert_eq!(fixture.manifest.prior_lookup_count, 64);

    let canonical_target = fixture
        .game_ids
        .first()
        .expect("fixture has an active Game");
    let prior_ids = (1_u128..=256)
        .map(|index| format!("{:032x}", (0x78_u128 << 120) | index))
        .collect::<Vec<_>>();
    let mut seed = String::from("BEGIN IMMEDIATE;");
    for prior_id in &prior_ids {
        use std::fmt::Write as _;
        writeln!(
            &mut seed,
            "INSERT INTO game (
                 game_id, platform_id, lifecycle_state, grouping_revision,
                 fallback_title, fallback_title_provenance, hydration_state,
                 created_at, updated_at
             ) VALUES (
                 '{prior_id}', 'nintendo.gb', 'redirected', 1,
                 'Observer prior lookup source', 'local_fallback',
                 'partially_hydrated', '1', '1'
             );
             INSERT INTO game_redirect (game_id, canonical_game_id, created_at)
             VALUES ('{prior_id}', '{canonical_target}', '2');"
        )
        .expect("redirect fixture SQL is assembled");
    }
    seed.push_str("COMMIT;");
    executor
        .with_connection_for_tests(
            observer_context("seed_prior_redirects"),
            move |connection| connection.execute_batch(&seed),
        )
        .expect("all direct redirect sources are seeded");

    let membership_check =
        rusqlite::Connection::open(&database_path).expect("independent read connection opens");
    for prior_id in &prior_ids {
        let active_rows: i64 = membership_check
            .query_row(
                "SELECT COUNT(*) FROM game_library_row WHERE game_id = ?1",
                [prior_id],
                |row| row.get(0),
            )
            .expect("membership status is readable");
        assert_eq!(active_rows, 0, "prior source is outside membership");
    }
    drop(membership_check);

    let game_ids = prior_ids
        .iter()
        .map(|id| argus_domain::GameId::try_from(id.as_str()).expect("canonical GameId"))
        .collect::<Vec<_>>();
    let encoded = queries
        .all_active_library_membership(
            observer_context("membership_256_found_prior_ids"),
            &game_ids,
            ObserverCancellationHandle::new(),
        )
        .expect("all 256 direct prior lookups complete through the production query");
    let result: serde_json::Value =
        serde_json::from_slice(&encoded).expect("complete membership response is JSON");
    let lookups = result["priorLookups"]
        .as_array()
        .expect("prior lookup results are present");
    assert_eq!(lookups.len(), 256);
    let returned_ids = lookups
        .iter()
        .map(|lookup| {
            assert_eq!(lookup["result"]["kind"], "Redirected");
            assert_eq!(lookup["result"]["canonicalGameId"], *canonical_target);
            lookup["requestedGameId"]
                .as_str()
                .expect("lookup has a requested GameId")
                .to_owned()
        })
        .collect::<BTreeSet<_>>();
    assert_eq!(returned_ids, prior_ids.iter().cloned().collect());

    let mut one_over = game_ids.clone();
    one_over.push(
        argus_domain::GameId::try_from("79000000000000000000000000000001")
            .expect("one-over GameId is canonical"),
    );
    assert!(matches!(
        queries.all_active_library_membership(
            observer_context("membership_257_prior_ids"),
            &one_over,
            ObserverCancellationHandle::new(),
        ),
        Err(argus_infrastructure::sqlite::ObserverV1QueryError::ResourceLimitExceeded)
    ));

    let response_cap = encoded
        .len()
        .checked_sub(1)
        .expect("successful response is nonempty");
    let response_limited = SqliteObserverV1Queries::new(
        executor,
        ObserverV1ResourceLimits::new(response_cap, 8, 64, 256, 16),
    );
    let without_prior_ids = response_limited
        .all_active_library_membership(
            observer_context("membership_within_response_limit"),
            &[],
            ObserverCancellationHandle::new(),
        )
        .expect("the independent response limit permits the membership result alone");
    assert!(without_prior_ids.len() < response_cap);
    assert!(matches!(
        response_limited.all_active_library_membership(
            observer_context("membership_response_limit_rejects_prior_results"),
            &game_ids,
            ObserverCancellationHandle::new(),
        ),
        Err(argus_infrastructure::sqlite::ObserverV1QueryError::ResourceLimitExceeded)
    ));
}

#[test]
fn production_feature_decodes_only_correlated_cancel_control() {
    let body = encode_json(&json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "control": "Cancel"
    }));
    let decoded = decode_observer_cancellation_v1(&body)
        .expect("a canonical cancellation control must be accepted");
    assert_eq!(
        decoded.identities(),
        (
            "00000000000000000000000000000001",
            "00000000000000000000000000000002",
            "00000000000000000000000000000003"
        )
    );

    let wrong_control = json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 1,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "control": "AnythingElse"
    });
    assert_eq!(
        decode_observer_cancellation_v1(&encode_json(&wrong_control)),
        Err(ObserverV1RequestDecodeError::MalformedRequest)
    );
}

#[test]
fn production_feature_correlates_only_unambiguous_failure_responses() {
    let unsupported_version = encode_json(&json!({
        "protocol_id": "argus.product-observer",
        "protocol_version": 2,
        "request_id": "00000000000000000000000000000001",
        "connection_id": "00000000000000000000000000000002",
        "attempt_id": "00000000000000000000000000000003",
        "remaining_budget_ms": 2_000,
        "operation": { "kind": "FutureOperation" }
    }));
    let correlation = correlate_observer_request_v1(&unsupported_version)
        .expect("valid identities can correlate a typed unsupported-version response");
    assert_eq!(
        correlation.identities(),
        (
            "00000000000000000000000000000001",
            "00000000000000000000000000000002",
            "00000000000000000000000000000003"
        )
    );

    let duplicate_identity = br#"{"protocol_id":"argus.product-observer","request_id":"00000000000000000000000000000001","request_id":"00000000000000000000000000000004","connection_id":"00000000000000000000000000000002","attempt_id":"00000000000000000000000000000003"}"#;
    assert!(correlate_observer_request_v1(duplicate_identity).is_none());
    assert!(correlate_observer_request_v1(
        br#"{"protocol_id":"argus.product-observer","request_id":"bad","connection_id":"00000000000000000000000000000002","attempt_id":"00000000000000000000000000000003"}"#
    )
    .is_none());
}

#[test]
fn observer_request_deadline_expiry_cancels_active_work() {
    let cancellation = ObserverCancellationHandle::new();

    cancellation.expire_request();

    assert!(cancellation.is_cancelled());
    assert!(cancellation.deadline_exceeded());
}
