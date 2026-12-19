package com.acme.portal;

import org.springframework.jdbc.core.JdbcTemplate;

/** Legacy notes screen, menu entry was removed in 2022. */
public class CustomerNotesOldRepository {
    private final JdbcTemplate jdbc;
    public CustomerNotesOldRepository(JdbcTemplate jdbc) { this.jdbc = jdbc; }

    public java.util.List<String> notesFor(long customerId) {
        return jdbc.queryForList("SELECT note FROM app.customer_notes_old WHERE customer_id = ?", String.class, customerId);
    }
}
