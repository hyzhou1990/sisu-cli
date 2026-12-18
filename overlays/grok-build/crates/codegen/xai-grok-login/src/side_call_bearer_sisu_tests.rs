use std::sync::Arc;

use base64::Engine as _;
use wiremock::matchers::{header, method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};
use xai_grok_test_support::EnvGuard;
use xai_grok_tools::implementations::grok_build::image_gen::{ImageGenClient, ImageGenConfig};
use xai_grok_tools::types::ApiKeyProvider;
use xai_grok_tools::types::api_key_provider::SideCallBearerError;

use super::SharedAuthKeyProvider;
use crate::config::GrokComConfig;
use crate::{AuthManager, AuthMode, GrokAuth};

fn manager_with(dir: &tempfile::TempDir, auth: Option<GrokAuth>) -> Arc<AuthManager> {
    let mgr = Arc::new(AuthManager::new(dir.path(), GrokComConfig::default()));
    if let Some(a) = auth {
        mgr.hot_swap(a);
    }
    mgr
}

#[tokio::test(flavor = "current_thread")]
#[serial_test::serial]
async fn sisu_access_point_image_gen_uses_sisu_token_without_xai_api_key() {
    let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
    let _tok = EnvGuard::set("SISU_TOKEN", "sisu-jwt-imagine");
    let _xai = EnvGuard::unset("XAI_API_KEY");
    let _legacy = EnvGuard::unset("GROK_CODE_XAI_API_KEY");

    let dir = tempfile::tempdir().unwrap();
    // Even with no AuthStore session (or a leftover grok key), SiSu mode uses SISU_TOKEN.
    let mgr = manager_with(&dir, None);
    assert_eq!(Ok("sisu-jwt-imagine".to_owned()), mgr.side_call_bearer());
    assert_eq!(
        Ok("sisu-jwt-imagine".to_owned()),
        mgr.side_call_bearer_async().await
    );

    let provider = SharedAuthKeyProvider(mgr.clone());
    assert_eq!(
        Some("sisu-jwt-imagine".to_owned()),
        provider.current_api_key()
    );
    assert_eq!(
        Some("sisu-jwt-imagine".to_owned()),
        provider.current_api_key_async().await
    );

    let server = MockServer::start().await;
    let b64 = base64::engine::general_purpose::STANDARD.encode(b"sisu-cat-jpg");
    Mock::given(method("POST"))
        .and(path("/api/runtime/v1/images/generations"))
        .and(header("authorization", "Bearer sisu-jwt-imagine"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(serde_json::json!({ "data": [{ "b64_json": b64 }] })),
        )
        .expect(1)
        .mount(&server)
        .await;

    let config = ImageGenConfig::Enabled {
        api_key: None,
        base_url: format!("{}/api/runtime/v1", server.uri()),
        extra_headers: indexmap::IndexMap::new(),
        image_gen_enabled: true,
        image_edit_enabled: true,
        model_override: None,
        edit_model_override: None,
        tier_restricted: false,
    };
    let client = ImageGenClient::new(&config, Some(Arc::new(SharedAuthKeyProvider(mgr)))).unwrap();
    let bytes = client.generate("a cat", "1:1").await.unwrap();
    assert_eq!(b"sisu-cat-jpg".to_vec(), bytes);
}

#[tokio::test(flavor = "current_thread")]
#[serial_test::serial]
async fn sisu_access_point_without_token_refuses_leftover_grok_auth() {
    let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
    let _tok = EnvGuard::unset("SISU_TOKEN");
    let _xai = EnvGuard::unset("XAI_API_KEY");
    let _legacy = EnvGuard::unset("GROK_CODE_XAI_API_KEY");

    let dir = tempfile::tempdir().unwrap();
    let mgr = manager_with(
        &dir,
        Some(GrokAuth {
            key: "leftover-grok-key".to_owned(),
            auth_mode: AuthMode::ApiKey,
            ..GrokAuth::test_default()
        }),
    );

    assert_eq!(Err(SideCallBearerError::Missing), mgr.side_call_bearer());
    assert_eq!(
        Err(SideCallBearerError::Missing),
        mgr.side_call_bearer_async().await
    );
    let provider = SharedAuthKeyProvider(mgr);
    assert_eq!(None, provider.current_api_key());
    assert_eq!(None, provider.current_api_key_async().await);
}
