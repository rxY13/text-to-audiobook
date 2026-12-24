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

    @AfterEach void stop() { server.stop(0); }

    private void snapshot(String status) {
        String json = """
                {"id":"%s","status":"%s","done":1,"total":1}
                """.formatted(ID, status);
        responses.add(new Reply(200, json.getBytes(UTF_8)));
    }

    @Test void submitPreservesKeyAndChineseCharacters() throws Exception {
        snapshot("queued");
        assertEquals(ID, client.submit("测试", "中文内容", "zh", "demo-tone", "request-42").id());
        assertEquals("request-42", requestKey.get());
        assertTrue(requestBody.get().contains("中文内容"));
        assertTrue(requestBody.get().contains("\"profile_id\":\"demo-tone\""));
    }

    @Test void transientReadErrorIsRetriedButMergingIsNotCompletion() throws Exception {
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
        responses.add(new Reply(401, new byte[0]));
        var ex = assertThrows(SuisenClient.ApiException.class,
                () -> client.await(ID, Duration.ofSeconds(2), j -> {}));
        assertEquals(401, ex.status());
        assertEquals(1, requests.get());
    }

    @Test void consecutiveTransientFailuresStopAfterThreeRetries() {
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
        snapshot("paused");
        assertEquals("paused", client.await(ID, Duration.ofSeconds(2), j -> {}).status());
        assertEquals(1, requests.get());
    }

    @Test void expiredBudgetMakesNoNetworkRequest() {
        assertThrows(HttpTimeoutException.class, () -> client.await(ID, Duration.ZERO, j -> {}));
        assertEquals(0, requests.get());
    }

    @Test void corruptArchiveNeverReplacesAUserFile(@TempDir Path dir) throws Exception {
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
        responses.add(new Reply(503, new byte[0]));
        var error = assertThrows(SuisenClient.ApiException.class,
                () -> client.submit("A", "B", "en", null, "same-key"));
        assertEquals(503, error.status());
        assertEquals(1, requests.get());
    }

    @Test void slowBodyAfterRetryCannotReportLateCompletion() {
        responses.add(new Reply(503, new byte[0]));
        snapshot("completed");
        responses.set(1, new Reply(200, responses.get(1).data(), 2000, 0));
        long start = System.nanoTime();
        assertThrows(HttpTimeoutException.class,
                () -> client.await(ID, Duration.ofMillis(800), job -> fail("late progress")));
        assertTrue(System.nanoTime() - start < Duration.ofMillis(1600).toNanos());
        assertEquals(2, requests.get());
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
}
