package com.cinesense.api;

import java.time.Duration;
import org.springframework.http.client.SimpleClientHttpRequestFactory;
import org.springframework.web.client.RestClient;

/** Shared bounded HTTP client for Spring-to-FastAPI requests. */
final class AiServiceRestClient {
    private static final Duration CONNECT_TIMEOUT = Duration.ofSeconds(5);
    // Cold query-embedding initialization can be slow on a CPU-only development host.
    private static final Duration RESPONSE_TIMEOUT = Duration.ofSeconds(120);

    private AiServiceRestClient() {}

    static RestClient create(String baseUrl) {
        SimpleClientHttpRequestFactory requests = new SimpleClientHttpRequestFactory();
        requests.setConnectTimeout(CONNECT_TIMEOUT);
        requests.setReadTimeout(RESPONSE_TIMEOUT);
        return RestClient.builder().baseUrl(baseUrl).requestFactory(requests).build();
    }
}
