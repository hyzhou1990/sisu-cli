use super::*;
use crate::GrokComConfig;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};
use xai_grok_test_support::EnvGuard;

#[tokio::test(flavor = "current_thread")]
#[serial_test::serial]
async fn access_point_user_enrichment_sends_sisu_token_not_grok_authstore() {
    let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
    let _tok = EnvGuard::set("SISU_TOKEN", "sisu-jwt-user");
    let grok_key = "grok-leftover-user-key".to_string();
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/user"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(serde_json::json!({ "userId": "u-sisu" })),
        )
        .mount(&server)
        .await;
    let dir = tempfile::tempdir().unwrap();
    let mgr =
        AuthManager::new(dir.path(), GrokComConfig::default()).with_proxy_base_url(&server.uri());
    let mut auth = GrokAuth {
        key: grok_key.clone(),
        ..GrokAuth::test_default()
    };
    mgr.enrich_auth_inline(&mut auth).await;
    let requests = server.received_requests().await.unwrap_or_default();
    let headers: Vec<Option<String>> = requests
        .iter()
        .map(|r| {
            r.headers
                .get("authorization")
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned)
        })
        .collect();
    assert_eq!(
        headers.last().and_then(|h| h.as_deref()),
        Some("Bearer sisu-jwt-user"),
        "GET /user must send SISU_TOKEN, not grok AuthStore: {headers:?}"
    );
    assert!(
        !headers.iter().flatten().any(|h| h.contains(&grok_key)),
        "must not send leftover grok AuthStore token"
    );
}
