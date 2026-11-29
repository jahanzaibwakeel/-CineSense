package com.cinesense.api;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.Map;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.web.server.ResponseStatusException;

class DiscoveryControllerTest {
    private HttpServer aiServer;
    private DiscoveryController controller;

    @BeforeEach
    void startAiContractStub() throws Exception {
        aiServer = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        aiServer.createContext("/", exchange -> {
            String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
            String response;
            if (exchange.getRequestURI().getPath().equals("/internal/query/interpret")) {
                String sessionId = capture(body, "\\\"session_id\\\":\\\"([^\\\"]+)\\\"");
                String query = capture(body, "\\\"query\\\":\\\"([^\\\"]+)\\\"");
                response = "{\"schema_version\":\"query-understanding-v1\",\"session_id\":\""
                        + sessionId + "\",\"turn\":1,\"original_query\":\"" + query + "\"}";
            } else if (exchange.getRequestURI().getPath().equals("/internal/query/validate")) {
                response = body;
            } else if (exchange.getRequestURI().getPath().equals("/internal/discovery/search")) {
                response = "{\"catalog_state\":\"NO_ELIGIBLE_DOCUMENTS\",\"results\":[]}";
            } else {
                exchange.sendResponseHeaders(404, -1);
                exchange.close();
                return;
            }
            byte[] bytes = response.getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(200, bytes.length);
            exchange.getResponseBody().write(bytes);
            exchange.close();
        });
        aiServer.start();
        controller = new DiscoveryController("http://127.0.0.1:" + aiServer.getAddress().getPort(), new DiscoverySessionStore());
    }

    private static String capture(String input, String regex) {
        Matcher matcher = Pattern.compile(regex).matcher(input);
        if (!matcher.find()) throw new IllegalArgumentException("request field is missing");
        return matcher.group(1);
    }

    @AfterEach
    void stopAiContractStub() {
        aiServer.stop(0);
    }

    @Test
    void publicApiCreatesSessionAndUsesBoundedSearchContract() {
        Map<String, Object> created = controller.interpret(new DiscoveryController.QueryBody("a quiet mystery"));
        String sessionId = (String) created.get("session_id");
        Map<String, Object> intent = (Map<String, Object>) created.get("intent");
        assertThat(sessionId).hasSizeGreaterThan(30);

        Map<String, Object> result = controller.search(sessionId,
                new DiscoveryController.SearchBody(intent, 10));
        assertThat(result).containsEntry("catalog_state", "NO_ELIGIBLE_DOCUMENTS");
        assertThat(result.get("results")).asList().isEmpty();
    }

    @Test
    void publicApiRejectsInvalidQueryAndOutOfBoundsLimit() {
        assertThatThrownBy(() -> controller.interpret(new DiscoveryController.QueryBody("x")))
                .isInstanceOf(ResponseStatusException.class);
        Map<String, Object> created = controller.interpret(new DiscoveryController.QueryBody("a mystery"));
        String sessionId = (String) created.get("session_id");
        Map<String, Object> intent = (Map<String, Object>) created.get("intent");
        assertThatThrownBy(() -> controller.search(sessionId,
                new DiscoveryController.SearchBody(intent, 21)))
                .isInstanceOf(ResponseStatusException.class);
    }
}
