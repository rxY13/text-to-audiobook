package io.github.rxy13.suisen;

import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.UUID;

/** UTF-8 book import, progress tracking and ZIP export for a headless workstation. */
public final class Main {
    private static final String USAGE = """
            SUISEN_TOKEN=<token>  SUISEN_URL=http://127.0.0.1:8796
            suisen submit FILE [zh|ja|en] [KEY]
            suisen status|pause|resume|cancel ID
            suisen export ID OUTPUT.zip
            Use --env-path instead of FILE or OUTPUT.zip to read SUISEN_PATH.
            Select a specific TTS connection with SUISEN_PROFILE (optional).
            """;

    public static void main(String[] args) {
        if (args.length == 0 || args[0].equals("--help")) {
            System.out.println(USAGE);
            return;
        }
        try {
            run(args);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            System.err.println("Stopped waiting; server-side work has not been cancelled.");
            System.exit(130);
        } catch (Exception failure) {
            System.err.println(failure.getMessage());
            System.exit(1);
        }
    }

    private static Path filePath(String argument) {
        if (!argument.equals("--env-path")) return Path.of(argument);
        String path = System.getenv("SUISEN_PATH");
        if (path == null || path.isBlank()) throw new IllegalArgumentException("Set SUISEN_PATH first.");
        return Path.of(path);
    }

    private static void run(String[] args) throws Exception {
        if (args.length < 2) throw new IllegalArgumentException(USAGE);
        URI base = URI.create(System.getenv().getOrDefault("SUISEN_URL", "http://127.0.0.1:8796"));
        var client = new SuisenClient(base, System.getenv("SUISEN_TOKEN"));
        switch (args[0]) {
            case "submit" -> {
                if (args.length > 4) throw new IllegalArgumentException(USAGE);
                Path path = filePath(args[1]);
                String lang = args.length >= 3 ? args[2] : "zh";
                String key = args.length == 4 ? args[3] : UUID.randomUUID().toString();
                System.err.println("Idempotency-Key: " + key);
                String text;
                try {
                    text = Files.readString(path);
                } catch (java.nio.charset.CharacterCodingException invalid) {
                    throw new IllegalArgumentException("Please save the input file as UTF-8.", invalid);
                }
                if (text.startsWith("\uFEFF")) text = text.substring(1);
                Job job = client.submit(path.getFileName().toString(), text,
                        lang, System.getenv("SUISEN_PROFILE"), key);
                // stdout is just the ID, so shells can pass it to export without parsing JSON.
                System.out.println(job.id());
            }
            case "status" -> print(client.status(args[1]));
            case "pause", "resume", "cancel" -> print(client.control(args[1], args[0]));
            case "export" -> {
                if (args.length != 3) throw new IllegalArgumentException(USAGE);
                Job job = client.await(args[1], Duration.ofHours(24), Main::print);
                if (!job.status().equals("completed")) {
                    throw new IllegalStateException("Not exporting: " + job.status()
                            + ". Inspect this job in the workbench before resuming.");
                }
                System.out.println(client.download(job.id(), filePath(args[2])));
            }
            default -> throw new IllegalArgumentException(USAGE);
        }
    }

    private static void print(Job job) {
        System.err.printf("%s  %s  %d/%d%n", job.id(), job.status(), job.done(), job.total());
    }
}
