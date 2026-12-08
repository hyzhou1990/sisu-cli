//! SiSu access-point helpers. The env/auth core lives in `xai_grok_login::sisu_access_point`;
//! sampling-header stamping stays here because it needs `IndexMap`.

pub use xai_grok_login::sisu_access_point::*;

/// Stamp billed-turn headers onto a sampling `extra_headers` map.
/// Request id is per-request via [`sampling_header_injector`], never a static header.
pub fn stamp_sampling_headers(extra_headers: &mut indexmap::IndexMap<String, String>) {
    if !active() {
        return;
    }
    extra_headers
        .entry("x-sisu-client".to_string())
        .or_insert_with(|| "tui".to_string());
    extra_headers
        .entry("x-sisu-client-version".to_string())
        .or_insert_with(client_version);
    extra_headers.shift_remove("x-sisu-client-request-id");
    if let Ok(id) = std::env::var("SISU_CONVERSATION_ID") {
        let id = id.trim().to_string();
        if !id.is_empty() {
            extra_headers
                .entry("x-sisu-conversation-id".to_string())
                .or_insert(id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serial_test::serial;
    use xai_grok_test_support::EnvGuard;

    #[test]
    #[serial]
    fn aux_model_off_sisu_catalog_falls_back_to_session_model() {
        let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
        let resolved = crate::agent::config::resolve_aux_model_sampling_config(
            "grok-4.6",
            &indexmap::IndexMap::new(),
            &crate::agent::config::EndpointsConfig::default(),
            Some("jwt"),
            false,
            None,
            None,
        );
        assert!(resolved.is_none());
    }
    #[test]
    #[serial]
    fn sisu_token_alone_is_not_an_xai_api_key() {
        let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
        let _tok = EnvGuard::set("SISU_TOKEN", "jwt");
        let _xai = EnvGuard::unset("XAI_API_KEY");
        let _legacy = EnvGuard::unset("GROK_CODE_XAI_API_KEY");
        assert!(active());
        assert_eq!(sisu_token().as_deref(), Some("jwt"));
        assert!(!crate::agent::auth_method::has_xai_api_key_env());
    }
    #[test]
    #[serial]
    fn b_lite_xai_api_key_is_sisu_bearer_not_welcome_badge() {
        let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
        let _tok = EnvGuard::unset("SISU_TOKEN");
        let _xai = EnvGuard::set("XAI_API_KEY", "jwt-from-b-lite");
        let _legacy = EnvGuard::unset("GROK_CODE_XAI_API_KEY");
        assert!(active());
        assert_eq!(sisu_token().as_deref(), Some("jwt-from-b-lite"));
        assert!(!crate::agent::auth_method::has_xai_api_key_env());
    }
    #[test]
    #[serial]
    fn stamp_sampling_headers_sets_client_and_skips_request_id() {
        let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
        let _ver = EnvGuard::set("SISU_CLIENT_VERSION", "0.3.0");
        let _cid = EnvGuard::unset("SISU_CONVERSATION_ID");
        let mut headers = indexmap::IndexMap::new();
        stamp_sampling_headers(&mut headers);
        assert_eq!(headers.get("x-sisu-client").map(String::as_str), Some("tui"));
        assert_eq!(
            headers.get("x-sisu-client-version").map(String::as_str),
            Some("0.3.0")
        );
        assert!(!headers.contains_key("x-sisu-client-request-id"));
        assert!(!headers.contains_key("x-sisu-conversation-id"));
        let injector = sampling_header_injector().expect("injector");
        let mut map = reqwest::header::HeaderMap::new();
        injector.inject(&mut map);
        let first = map
            .get("x-sisu-client-request-id")
            .expect("request id")
            .clone();
        let mut map2 = reqwest::header::HeaderMap::new();
        injector.inject(&mut map2);
        let second = map2
            .get("x-sisu-client-request-id")
            .expect("request id")
            .clone();
        assert_ne!(first, second);
    }
    #[test]
    #[serial]
    fn stamp_sampling_headers_keeps_stable_conversation_id() {
        let _ap = EnvGuard::set("SISU_ACCESS_POINT", "1");
        let _cid = EnvGuard::set(
            "SISU_CONVERSATION_ID",
            "11111111-1111-1111-1111-111111111111",
        );
        let mut headers = indexmap::IndexMap::new();
        stamp_sampling_headers(&mut headers);
        assert_eq!(
            headers.get("x-sisu-conversation-id").map(String::as_str),
            Some("11111111-1111-1111-1111-111111111111")
        );
    }
    #[test]
    #[serial]
    fn stamp_sampling_headers_is_noop_when_not_access_point() {
        let _off = EnvGuard::unset("SISU_ACCESS_POINT");
        let mut headers = indexmap::IndexMap::new();
        headers.insert("keep".to_string(), "me".to_string());
        stamp_sampling_headers(&mut headers);
        assert_eq!(headers.len(), 1);
        assert_eq!(headers.get("keep").map(String::as_str), Some("me"));
        assert!(sampling_header_injector().is_none());
    }
}
