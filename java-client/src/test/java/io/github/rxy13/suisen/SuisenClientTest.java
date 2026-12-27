package io.github.rxy13.suisen;

import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpTimeoutException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.junit.jupiter.api.Assertions.*;

class SuisenClientTest {
    private static final String ID = "0123456789abcdef0123456789abcdef";
    private final AtomicInteger requests = new AtomicInteger();
    private final AtomicReference<String> requestKey = new AtomicReference<>();
    private final AtomicReference<String> requestBody = new AtomicReference<>();
    private static final String STATUS = "GET /api/jobs/" + ID;
    private static final String ZIP = "GET /files/" + ID + "/%E6%9C%89%E5%A3%B0%E4%B9%A6.zip";
    private final List<String> actual = new java.util.concurrent.CopyOnWriteArrayList<>();
    private List<String> expected = List.of();
    private HttpServer server;
    private SuisenClient client;
    private final List<Reply> responses = new ArrayList<>();
    private record Reply(int status, byte[] data, int delayMs, int missing) {
        Reply(int status, byte[] data) { this(status, data, 0, 0); }
    }

    @BeforeEach void start() throws IOException {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/", exchange -> {
            try (exchange) {
                actual.add(exchange.getRequestMethod() + " " + exchange.getRequestURI().toASCIIString());
                int index = requests.getAndIncrement();
                requestKey.set(exchange.getRequestHeaders().getFirst("Idempotency-Key"));
                requestBody.set(new String(exchange.getRequestBody().readAllBytes(), UTF_8));
                if (!"Bearer fixture".equals(exchange.getRequestHeaders().getFirst("Authorization"))) {
                    exchange.sendResponseHeaders(401, -1);
                    return;
                }
                var reply = responses.get(Math.min(index, responses.size() - 1));
                if (reply.missing() > 0) exchange.getResponseHeaders().set("Connection", "close");
                exchange.sendResponseHeaders(reply.status(), reply.data().length + reply.missing());
                if (reply.delayMs() > 0) {
                    exchange.getResponseBody().flush();
                    try {
                        Thread.sleep(reply.delayMs());
                    } catch (InterruptedException interrupted) {
                        Thread.currentThread().interrupt();
                        return;
                    }
                }
                exchange.getResponseBody().write(reply.data());
            }
        });
        server.start();
        client = new SuisenClient(URI.create("http://127.0.0.1:" + server.getAddress().getPort()), "fixture");
    }

    @AfterEach void stop() {
        server.stop(0);
        assertEquals(expected, actual);
    }

    private void snapshot(String status) {
        String json = """
                {"id":"%s","status":"%s","done":1,"total":1}
                """.formatted(ID, status);
        responses.add(new Reply(200, json.getBytes(UTF_8)));
    }

    @Test void submitPreservesKeyAndChineseCharacters() throws Exception {
        expected = List.of("POST /api/jobs");
        snapshot("queued");
        assertEquals(ID, client.submit("测试", "中文内容", "zh", "demo-tone", "request-42").id());
        assertEquals("request-42", requestKey.get());
        assertTrue(requestBody.get().contains("中文内容"));
        assertTrue(requestBody.get().contains("\"profile_id\":\"demo-tone\""));
    }

    @Test void transientReadErrorIsRetriedButMergingIsNotCompletion() throws Exception {
        expected = List.of(STATUS, STATUS, STATUS);
        responses.add(new Reply(503, new byte[0]));
        snapshot("merging");
        snapshot("completed");
        List<String> progress = new ArrayList<>();
        var result = client.await(ID, Duration.ofSeconds(5), j -> progress.add(j.status()));
        assertEquals(List.of("merging", "completed"), progress);
        assertFalse(result.active());
        assertEquals(3, requests.get());
    }

    @Test void authenticationIsNotRetried() {
        expected = List.of(STATUS);
        responses.add(new Reply(401, new byte[0]));
        var ex = assertThrows(SuisenClient.ApiException.class,
                () -> client.await(ID, Duration.ofSeconds(2), j -> {}));
        assertEquals(401, ex.status());
        assertEquals(1, requests.get());
    }

    @Test void consecutiveTransientFailuresStopAfterThreeRetries() {
        expected = List.of(STATUS, STATUS, STATUS, STATUS);
        for (int status : List.of(429, 502, 503, 504)) {
            responses.add(new Reply(status, new byte[0]));
        }
        snapshot("completed");
        var error = assertThrows(SuisenClient.ApiException.class,
                () -> client.await(ID, Duration.ofSeconds(8), job -> fail("unexpected progress")));
        assertEquals(504, error.status());
        assertEquals(4, requests.get());
    }

    @Test void noImplicitRetryOfWritesOrConflicts() {
        expected = List.of("POST /api/jobs/" + ID + "/pause", "POST /api/jobs");
        responses.add(new Reply(503, new byte[0]));
        responses.add(new Reply(409, new byte[0]));
        assertThrows(SuisenClient.ApiException.class, () -> client.control(ID, "pause"));
        assertEquals(1, requests.get());
        var ex = assertThrows(SuisenClient.ApiException.class,
                () -> client.submit("A", "B", "en", null, "used-key"));
        assertEquals(409, ex.status());
        assertEquals(2, requests.get());
    }

    @Test void pausedIsNotSuccessAndDoesNotSpin() throws Exception {
        expected = List.of(STATUS);
        snapshot("paused");
        assertEquals("paused", client.await(ID, Duration.ofSeconds(2), j -> {}).status());
        assertEquals(1, requests.get());
    }

    @Test void expiredBudgetMakesNoNetworkRequest() {
        assertThrows(HttpTimeoutException.class, () -> client.await(ID, Duration.ZERO, j -> {}));
        assertEquals(0, requests.get());
    }

    @Test void corruptArchiveNeverReplacesAUserFile(@TempDir Path dir) throws Exception {
        this.expected = List.of(ZIP);
        responses.add(new Reply(200, "not a ZIP".getBytes(UTF_8)));
        Path out = dir.resolve("new.zip");
        assertThrows(IOException.class, () -> client.download(ID, out));
        try (var files = Files.list(dir)) {
            assertEquals(0, files.count());
        }
        Files.writeString(out, "original");
        assertThrows(IOException.class, () -> client.download(ID, out));
        assertEquals("original", Files.readString(out));
        assertEquals(1, requests.get());
    }

    @Test void submitDoesNotReplay503() {
        expected = List.of("POST /api/jobs");
        responses.add(new Reply(503, new byte[0]));
        var error = assertThrows(SuisenClient.ApiException.class,
                () -> client.submit("A", "B", "en", null, "same-key"));
        assertEquals(503, error.status());
        assertEquals(1, requests.get());
    }

    @Test void slowBodyAfterRetryCannotReportLateCompletion() throws Exception {
        expected = List.of(STATUS, STATUS, STATUS);
        // Establish the loopback connection before measuring the retry budget.
        snapshot("queued");
        responses.add(new Reply(503, new byte[0]));
        snapshot("completed");
        responses.set(2, new Reply(200, responses.get(2).data(), 2000, 0));
        assertEquals("queued", client.status(ID).status());
        long start = System.nanoTime();
        assertThrows(HttpTimeoutException.class,
                () -> client.await(ID, Duration.ofMillis(800), job -> fail("late progress")));
        assertTrue(System.nanoTime() - start < Duration.ofMillis(1600).toNanos());
        assertEquals(3, requests.get());
    }

    private static byte[] chapterZip(String... precedingEntries) throws IOException {
        var bytes = new ByteArrayOutputStream();
        try (var zip = new ZipOutputStream(bytes)) {
            for (String name : precedingEntries) {
                zip.putNextEntry(new ZipEntry(name));
                zip.write("test text".getBytes(UTF_8));
                zip.closeEntry();
            }
            zip.putNextEntry(new ZipEntry("第一章.wav"));
            zip.write("RIFF".getBytes(UTF_8));
            zip.closeEntry();
        }
        return bytes.toByteArray();
    }

    private void failedDownload(Path dir, Reply reply, Class<? extends IOException> expected)
            throws IOException {
        this.expected = List.of(ZIP);
        responses.add(reply);
        Path out = dir.resolve("book.zip");
        assertThrows(expected, () -> client.download(ID, out, Duration.ofMillis(800)));
        try (var files = Files.list(dir)) {
            assertEquals(0, files.count());
        }
    }

    private static void corruptFirstCentralCrc(byte[] data) {
        // These fixtures have a 22-byte end record without a comment.
        int central = java.nio.ByteBuffer.wrap(data).order(java.nio.ByteOrder.LITTLE_ENDIAN)
                .getInt(data.length - 6);
        data[central + 16] ^= 1;
    }

    @Test void badCentralCrcIsRejected(@TempDir Path dir) throws IOException {
        byte[] data = chapterZip();
        corruptFirstCentralCrc(data);
        failedDownload(dir, new Reply(200, data), IOException.class);
    }

    @Test void corruptSourceTextAlsoRejectsTheArchive(@TempDir Path dir) throws IOException {
        byte[] data = chapterZip("原文.txt");
        corruptFirstCentralCrc(data);
        failedDownload(dir, new Reply(200, data), IOException.class);
    }

    @Test void truncatedTransportIsRejectedEvenWithValidZip(@TempDir Path dir) throws IOException {
        failedDownload(dir, new Reply(200, chapterZip(), 0, 20), IOException.class);
    }

    @Test void stalledDownloadIsCleanedUp(@TempDir Path dir) throws IOException {
        failedDownload(dir, new Reply(200, chapterZip(), 2000, 0), HttpTimeoutException.class);
    }

    @Test void zipWithChapterIsPublished(@TempDir Path dir) throws Exception {
        this.expected = List.of(ZIP);
        byte[] bytes = chapterZip();
        responses.add(new Reply(200, bytes));
        assertArrayEquals(bytes, Files.readAllBytes(client.download(ID, dir.resolve("book.zip"))));
    }

    @Test void malformedTokenNeverAppearsInErrors() {
        var failure = assertThrows(IllegalArgumentException.class,
                () -> new SuisenClient(URI.create("http://127.0.0.1"), "invalid-fixture\n"));
        assertFalse(failure.getMessage().contains("invalid-fixture"));
    }

    @Test void refusesUnsafeEndpointsAndPathInjection() {
        assertThrows(IllegalArgumentException.class,
                () -> new SuisenClient(URI.create("http://example.invalid"), "fixture"));
        assertThrows(IllegalArgumentException.class, () -> client.status("../api/settings"));
        assertEquals(0, requests.get());
    }

    @Test void timeoutRecoversUnderPrefix() throws Exception {
        expected = List.of("GET /proxy/api/jobs/" + ID, "GET /proxy/api/jobs/" + ID);
        new SuisenClient(URI.create("https://host.example/subpath/"), "fixture");
        var base = URI.create("HTTP://LOCALHOST:" + server.getAddress().getPort() + "/proxy/");
        var shortPoll = new SuisenClient(base, "fixture", Duration.ofMillis(500));
        snapshot("completed");
        responses.add(0, new Reply(200, responses.get(0).data(), 650, 0));
        assertEquals("completed", shortPoll.await(ID, Duration.ofSeconds(5), j -> {}).status());
    }

    @Test void connectionRefusalRecovers() throws Exception {
        server.stop(0);
        startWithoutListening();
        expected = List.of(STATUS);
        var starter = new Thread(() -> {
            try {
                Thread.sleep(400);
                server.bind(address, 0);
                server.start();
            } catch (IOException e) {
                throw new java.io.UncheckedIOException(e);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
        });
        starter.start();
        assertEquals("completed", client.await(ID, Duration.ofSeconds(7), j -> {}).status());
        starter.join(2000);
    }

    private void startWithoutListening() throws IOException {
        try (var probe = new java.net.ServerSocket(0, 1, java.net.InetAddress.getByName("127.0.0.1"))) {
            client = new SuisenClient(URI.create("http://127.0.0.1:" + probe.getLocalPort()), "fixture");
            address = new InetSocketAddress("127.0.0.1", probe.getLocalPort());
        }
        server = HttpServer.create();
        snapshot("completed");
        server.createContext("/", exchange -> {
            try (exchange) {
                actual.add(exchange.getRequestMethod() + " " + exchange.getRequestURI().toASCIIString());
                byte[] data = responses.get(0).data();
                exchange.sendResponseHeaders(200, data.length);
                exchange.getResponseBody().write(data);
            }
        });
    }

    private InetSocketAddress address;

    @Test void interruptedDownloadPreservesException(@TempDir Path dir) throws Exception {
        this.expected = List.of(ZIP);
        responses.add(new Reply(200, chapterZip(), 1500, 0));
        var failure = new AtomicReference<Exception>();
        Thread download = new Thread(() -> {
            try {
                client.download(ID, dir.resolve("output.zip"));
            } catch (Exception e) {
                failure.set(e);
            }
        });
        download.start();
        for (int n = 0; actual.isEmpty() && n < 200; n++) Thread.sleep(10);
        Thread.sleep(100);
        download.interrupt();
        download.join(3000);
        assertInstanceOf(InterruptedException.class, failure.get());
        try (var files = Files.list(dir)) {
            assertEquals(0, files.count());
        }
    }
}
