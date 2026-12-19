package com.acme.portal;

public class AuditService {
    static final String INSERT = "INSERT INTO app.audit_events(actor, event, at) VALUES (?, ?, now())";
    static final String OUTBOX = "INSERT INTO app.event_outbox(topic, body) VALUES (?, ?::jsonb)";
}
