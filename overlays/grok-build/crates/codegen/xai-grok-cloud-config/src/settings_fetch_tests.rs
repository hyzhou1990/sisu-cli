use axum::Router;
use axum::http::StatusCode;
use axum::routing::get;

use super::*;

/// A mock cli-chat-proxy that serves `GET /settings` with a fixed status and body.
async fn start_settings_server(
    status: StatusCode,
    body: String,
) -> (String, tokio::task::JoinHandle<()>) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock settings server");
    let base = format!(
        "http://127.0.0.1:{}",
        listener
            .local_addr()
            .expect("mock settings server address")
            .port()
    );

    let app = Router::new().route(
        "/settings",
        get(move || {
            let body = body.clone();
            async move { (status, body) }
        }),
    );

    let handle = tokio::spawn(async move {
        axum::serve(listener, app)
            .await
            .expect("serve mock settings")
    });
    (base, handle)
}

/// Only a 401 returns `Rejected`.
/// Every other failure returns `Retry`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn settings_fetch_maps_status_to_outcome() {
    let auth = GrokAuth::test_default();
    let cases: [(StatusCode, &str, &str); 6] = [
        (StatusCode::OK, "{}", "Fetched"),
        (StatusCode::UNAUTHORIZED, "{}", "Rejected"),
        (StatusCode::FORBIDDEN, "{}", "Retry"), // 403 is ambiguous
        (StatusCode::TOO_MANY_REQUESTS, "{}", "Retry"),
        (StatusCode::INTERNAL_SERVER_ERROR, "{}", "Retry"),
        (StatusCode::OK, "not json", "Retry"),
    ];

    for (status, body, expected) in cases {
        let (base, server) = start_settings_server(status, body.to_string()).await;
        let auth = auth.clone();

        let outcome = tokio::task::spawn_blocking(move || {
            fetch_settings_blocking_with_attempts(&base, &auth, None, 1)
        })
        .await
        .expect("settings fetch task panicked");
        server.abort();

        let got = match outcome {
            SettingsFetch::Fetched(_) => "Fetched",
            SettingsFetch::Rejected => "Rejected",
            SettingsFetch::Retry => "Retry",
        };
        assert_eq!(got, expected, "status {status}, body {body:?}");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[serial_test::serial]
async fn access_point_settings_sends_sisu_token_not_grok_authstore() {
    struct Restore(Vec<(&'static str, Option<std::ffi::OsString>)>);
    impl Drop for Restore {
        fn drop(&mut self) {
            for (k, v) in self.0.drain(..) {
                match v {
                    Some(val) => unsafe { std::env::set_var(k, val) },
                    None => unsafe { std::env::remove_var(k) },
                }
            }
        }
    }
    let _restore = Restore(
        ["SISU_ACCESS_POINT", "SISU_TOKEN"]
            .into_iter()
            .map(|k| (k, std::env::var_os(k)))
            .collect(),
    );
    unsafe {
        std::env::set_var("SISU_ACCESS_POINT", "1");
        std::env::set_var("SISU_TOKEN", "sisu-jwt");
    }

    let grok_key = GrokAuth::test_default().key.clone();
    let seen = std::sync::Arc::new(std::sync::Mutex::new(Vec::<Option<String>>::new()));
    let seen_clone = seen.clone();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind mock settings server");
    let base = format!(
        "http://127.0.0.1:{}",
        listener.local_addr().expect("addr").port()
    );
    let app = Router::new().route(
        "/settings",
        get(move |headers: axum::http::HeaderMap| {
            let seen = seen_clone.clone();
            async move {
                seen.lock().unwrap().push(
                    headers
                        .get("authorization")
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned),
                );
                (StatusCode::OK, "{}")
            }
        }),
    );
    let server = tokio::spawn(async move { axum::serve(listener, app).await.expect("serve") });
    let auth = GrokAuth::test_default();
    let outcome = tokio::task::spawn_blocking(move || {
        fetch_settings_blocking_with_attempts(&base, &auth, None, 1)
    })
    .await
    .expect("settings fetch task panicked");
    server.abort();

    assert!(matches!(outcome, SettingsFetch::Fetched(_)));
    let headers = seen.lock().unwrap();
    assert_eq!(
        headers.last().and_then(|h| h.as_deref()),
        Some("Bearer sisu-jwt"),
        "settings must send SISU_TOKEN, not grok AuthStore: {headers:?}"
    );
    assert!(
        !headers.iter().flatten().any(|h| h.contains(&grok_key)),
        "must not send leftover grok AuthStore token"
    );
}
