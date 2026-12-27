package io.github.rxy13.suisen;

import com.google.gson.Gson;
import com.google.gson.JsonParseException;
import com.google.gson.annotations.SerializedName;

import java.io.IOException;
import java.net.URI;
import java.net.SocketException;
import java.util.Locale;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.file.FileAlreadyExistsException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Set;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.Consumer;
import java.util.zip.CRC32;
import java.util.zip.ZipFile;

import static java.net.http.HttpRequest.BodyPublishers.ofString;
import static java.net.http.HttpResponse.BodyHandlers;
import static java.nio.charset.StandardCharsets.UTF_8;

/** Client for the asynchronous audiobook API. One client may be shared across threads. */
public final class SuisenClient {
    private static final Gson JSON = new Gson();
    private static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(15);
    private static final Set<Integer> TRANSIENT = Set.of(429, 502, 503, 504);
    private final URI base;
    private final String token;
    private final HttpClient http;

    private final Duration pollTimeout;

    public SuisenClient(URI base, String token) {
        this(base, token, REQUEST_TIMEOUT);
    }

    SuisenClient(URI base, String token, Duration pollTimeout) {
        this.pollTimeout = pollTimeout;
        if (base.getHost() == null || base.getUserInfo() != null || base.getQuery() != null
                || base.getFragment() != null || !base.getRawPath().matches("[a-zA-Z0-9_./~-]*")
                || !base.normalize().equals(base) || base.getPath().contains("..")) {
            throw new IllegalArgumentException("Invalid server address or path");
        }
        String host = base.getHost().toLowerCase(Locale.ROOT);
        String scheme = base.getScheme().toLowerCase(Locale.ROOT);
        boolean loopback = Set.of("localhost", "127.0.0.1", "[::1]").contains(host);
        if (!"https".equals(scheme) && !(loopback && "http".equals(scheme))) {
            throw new IllegalArgumentException("Use HTTPS outside loopback");
        }
        if (token == null || token.isBlank()) {
            throw new IllegalArgumentException("Set SUISEN_TOKEN first");
        }
        // HttpRequest may quote an invalid header, including the token, in errors.
        if (!token.matches("[!-~]+")) {
            throw new IllegalArgumentException("SUISEN_TOKEN must contain only visible ASCII characters");
        }
        String path = base.getRawPath();
        this.base = URI.create(scheme + "://" + host + (base.getPort() < 0 ? "" : ":" + base.getPort())
                + path + (path.endsWith("/") ? "" : "/"));
        this.token = token;
        this.http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5))
                .followRedirects(HttpClient.Redirect.NEVER).build();
    }

    public static final class ApiException extends IOException {
        private final int status;

        ApiException(int status) { this(status, ""); }

        ApiException(int status, String detail) {
            super("Text to Audiobook HTTP " + status + switch (status) {
                case 401 -> ": check SUISEN_TOKEN";
                case 409 -> ": submission key conflict or job not ready";
                default -> "";
            } + detail);
            this.status = status;
        }

        public int status() {
            return status;
        }
    }

    private record Book(String kind, String title, String text, String language,
                        @SerializedName("profile_id") String profile) {}

    public Job submit(String title, String text, String language, String profile, String key)
            throws IOException, InterruptedException {
        if (text == null || text.isBlank() || !Set.of("zh", "ja", "en").contains(language)) {
            throw new IllegalArgumentException("Expected non-empty text and zh, ja or en");
        }
        if (key == null || !key.matches("[a-zA-Z0-9._:-]{1,128}")) {
            throw new IllegalArgumentException("Invalid Idempotency-Key");
        }
        String payload = JSON.toJson(new Book("book", title, text, language, profile));
        HttpRequest request = request("/api/jobs", REQUEST_TIMEOUT)
                .header("Content-Type", "application/json; charset=utf-8")
                .header("Idempotency-Key", key)
                .POST(ofString(payload, UTF_8)).build();
        // The caller may repeat a timed-out submission with the same key. We never
        // replay a POST implicitly against an older server that might ignore it.
        return readJob(request);
    }

    public Job status(String id) throws IOException, InterruptedException {
        return status(id, REQUEST_TIMEOUT);
    }

    private Job status(String id, Duration timeout) throws IOException, InterruptedException {
        Job.checkId(id);
        return readJob(request("/api/jobs/" + id, timeout).GET().build());
    }

    public Job control(String id, String action) throws IOException, InterruptedException {
        Job.checkId(id);
        if (!Set.of("pause", "resume", "cancel").contains(action)) {
            throw new IllegalArgumentException("Unknown control action");
        }
        return readJob(request("/api/jobs/" + id + "/" + action, REQUEST_TIMEOUT)
                .header("Content-Type", "application/json").POST(ofString("{}")).build());
    }

    /** The deadline includes sleep and retries. A local timeout never cancels the remote job. */
    public Job await(String id, Duration budget, Consumer<Job> progress)
            throws IOException, InterruptedException {
        long start = System.nanoTime();
        int retries = 0;
        int previous = -1;
        long delayMs = 250;
        while (true) {
            long left = budget.toNanos() - (System.nanoTime() - start);
            if (left <= 0) throw new HttpTimeoutException("Job still pending: " + id);
            try {
                Job state = status(id, Duration.ofNanos(Math.min(left, pollTimeout.toNanos())));
                if (System.nanoTime() - start >= budget.toNanos()) {
                    throw new HttpTimeoutException("Job wait expired: " + id);
                }
                retries = 0;
                progress.accept(state);
                if (!state.active()) return state;
                delayMs = state.done() == previous ? Math.min(delayMs * 2, 3000) : 250;
                previous = state.done();
            } catch (SocketException | HttpTimeoutException failure) {
                if (++retries > 3) throw failure;
                delayMs = 250L << (retries - 1);
            } catch (ApiException failure) {
                if (!TRANSIENT.contains(failure.status()) || ++retries > 3) throw failure;
                delayMs = 250L << (retries - 1);
            }
            long remaining = budget.toNanos() - (System.nanoTime() - start);
            if (remaining > 0) Thread.sleep(Math.min(delayMs, remaining / 1_000_000 + 1));
        }
    }

    /** Stream to a sibling temporary file. Do not publish a partial or non-ZIP response. */
    public Path download(String id, Path destination) throws IOException, InterruptedException {
        return download(id, destination, Duration.ofHours(1));
    }

    Path download(String id, Path destination, Duration timeout) throws IOException, InterruptedException {
        Job.checkId(id);
        Path out = destination.toAbsolutePath();
        if (Files.exists(out)) throw new FileAlreadyExistsException(out.toString());
        Files.createDirectories(out.getParent());
        Path part = Files.createTempFile(out.getParent(), ".suisen-", ".part");
        try {
            HttpRequest request = request("/files/" + id + "/有声书.zip", timeout).GET().build();
            HttpResponse<Path> response = receive(request, info -> info.statusCode() == 200
                    ? BodyHandlers.ofFile(part, java.nio.file.StandardOpenOption.WRITE).apply(info)
                    : HttpResponse.BodySubscribers.replacing(null));
            if (response.statusCode() != 200) throw new ApiException(response.statusCode());
            verifyArchive(part);
            return Files.move(part, out);
        } catch (IOException | InterruptedException | RuntimeException failure) {
            for (int attempt = 0; ; attempt++) {
                try {
                    Files.deleteIfExists(part);
                    break;
                } catch (IOException cleanup) {
                    if (attempt == 3) {
                        failure.addSuppressed(cleanup);
                        break;
                    }
                    try {
                        Thread.sleep(25L << attempt);
                    } catch (InterruptedException interrupted) {
                        Thread.currentThread().interrupt();
                        failure.addSuppressed(interrupted);
                        break;
                    }
                }
            }
            throw failure;
        }
    }

    private static void verifyArchive(Path part) throws IOException {
        try (ZipFile zip = new ZipFile(part.toFile(), UTF_8)) {
            boolean chapter = false;
            byte[] buffer = new byte[65536];
            var entries = zip.entries();
            while (entries.hasMoreElements()) {
                var entry = entries.nextElement();
                chapter |= !entry.isDirectory() && entry.getName().endsWith(".wav");
                CRC32 crc = new CRC32();
                long size = 0;
                try (var in = zip.getInputStream(entry)) {
                    for (int n; (n = in.read(buffer)) != -1; ) {
                        crc.update(buffer, 0, n);
                        size += n;
                    }
                }
                if (size != entry.getSize() || crc.getValue() != entry.getCrc()) {
                    throw new IOException("ZIP entry size or CRC mismatch");
                }
            }
            if (!chapter) throw new IOException("Archive has no WAV chapters");
        }
    }

    // On JDK 17 the request timeout alone may stop at headers. Both body handlers
    // used here complete only after consuming the entire response.
    private <T> HttpResponse<T> receive(HttpRequest request, HttpResponse.BodyHandler<T> handler)
            throws IOException, InterruptedException {
        long start = System.nanoTime();
        long limit = request.timeout().orElseThrow().toNanos();
        var pending = http.sendAsync(request, handler);
        try {
            return pending.get(limit - (System.nanoTime() - start), TimeUnit.NANOSECONDS);
        } catch (TimeoutException expired) {
            pending.cancel(true);
            throw new HttpTimeoutException("HTTP response timed out");
        } catch (InterruptedException interrupted) {
            pending.cancel(true);
            throw interrupted;
        } catch (ExecutionException failed) {
            if (failed.getCause() instanceof IOException io) throw io;
            throw new IOException("HTTP request failed", failed.getCause());
        }
    }

    private HttpRequest.Builder request(String path, Duration timeout) {
        return HttpRequest.newBuilder(base.resolve(path.substring(1))).timeout(timeout)
                .header("Authorization", "Bearer " + token);
    }

    private String errorSummary(String body) {
        if (body.length() > 4096) return "";
        try {
            var error = com.google.gson.JsonParser.parseString(body).getAsJsonObject().get("error");
            if (error == null || !error.isJsonPrimitive() || !error.getAsJsonPrimitive().isString()) return "";
            String text = error.getAsString().replace(token, "***").replaceAll("[\\p{C}\\p{Z}]+", " ").strip();
            return text.isEmpty() ? "" : ": " + text.substring(0, Math.min(160, text.length()));
        } catch (JsonParseException | IllegalStateException ignored) {
            return "";
        }
    }

    private Job readJob(HttpRequest request) throws IOException, InterruptedException {
        var response = receive(request, BodyHandlers.ofString(UTF_8));
        if (response.statusCode() / 100 != 2) throw new ApiException(response.statusCode(), errorSummary(response.body()));
        try {
            Job job = JSON.fromJson(response.body(), Job.class);
            if (job == null) throw new IOException("Empty job response");
            return job;
        } catch (JsonParseException | IllegalArgumentException malformed) {
            throw new IOException("Malformed job response", malformed);
        }
    }
}
