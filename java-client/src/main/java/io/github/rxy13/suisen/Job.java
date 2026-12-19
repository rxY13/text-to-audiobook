package io.github.rxy13.suisen;

import java.util.Set;

/** A snapshot, not a long-lived connection to the model. */
public record Job(String id, String status, int done, int total, String error) {
    private static final Set<String> ACTIVE =
            Set.of("queued", "running", "merging", "pausing", "cancelling");
    private static final Set<String> STOPPED =
            Set.of("completed", "failed", "paused", "cancelled");

    public Job {
        checkId(id);
        if (status == null || (!ACTIVE.contains(status) && !STOPPED.contains(status))) {
            throw new IllegalArgumentException("Unknown job status: " + status);
        }
        if (done < 0 || total < 1 || done > total) {
            throw new IllegalArgumentException("Invalid job progress");
        }
    }

    static void checkId(String id) {
        if (id == null || !id.matches("[a-f0-9]{32}")) {
            throw new IllegalArgumentException("Expected a 32-character job ID");
        }
    }

    public boolean active() {
        return ACTIVE.contains(status);
    }
}
