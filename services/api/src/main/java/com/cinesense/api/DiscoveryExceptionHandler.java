package com.cinesense.api;

import java.util.Map;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.client.RestClientException;

@RestControllerAdvice
public final class DiscoveryExceptionHandler {
    @ExceptionHandler(RestClientException.class)
    public ResponseEntity<Map<String, String>> discoveryUnavailable(RestClientException ignored) {
        return ResponseEntity.status(HttpStatus.SERVICE_UNAVAILABLE)
                .body(Map.of("error", "discovery_unavailable", "message", "Discovery is temporarily unavailable. Please retry."));
    }
}
