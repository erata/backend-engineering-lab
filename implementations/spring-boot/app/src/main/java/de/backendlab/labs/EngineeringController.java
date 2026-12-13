package de.backendlab.labs;

import de.backendlab.experiments.Experiments;

import jakarta.annotation.PreDestroy;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Profile;
import org.springframework.web.bind.annotation.*;

import java.net.http.*;
import java.util.*;
import java.util.concurrent.*;

@Profile("lab")
@RestController
@RequestMapping("/lab")
public class EngineeringController {
    private final ExecutorService executor = Executors.newFixedThreadPool(32);
    private final HttpClient client = HttpClient.newHttpClient();

    @Value("${LAB_MOCK_URL:http://localhost:8090}")
    String mockBaseUrl;

    @PreDestroy
    public void stop() {
        executor.shutdownNow();
    }

    @PostMapping("/concurrency/reserve")
    public Object reserve(
            @RequestParam(defaultValue = "atomic") String mode,
            @RequestParam(defaultValue = "1000") int stock,
            @RequestParam(defaultValue = "2000") int requests) {
        return Experiments.reserve(mode, stock, requests, executor);
    }

    @GetMapping("/io/{mode}")
    public CompletionStage<List<String>> io(@PathVariable String mode) {
        return Experiments.io(client, mockBaseUrl, mode, executor);
    }

    @GetMapping("/io/concurrent-blocking")
    public CompletionStage<List<String>> concurrentBlocking(
            @RequestParam(defaultValue = "platform") String threadModel) {
        ExecutorService selected = executor;
        if (threadModel.equals("virtual")) {
            try {
                selected =
                        (ExecutorService)
                                Executors.class
                                        .getMethod("newVirtualThreadPerTaskExecutor")
                                        .invoke(null);
            } catch (ReflectiveOperationException exception) {
                throw new IllegalArgumentException("Virtual threads require Java 21+");
            }
        } else if (!threadModel.equals("platform"))
            throw new IllegalArgumentException("thread model");
        final ExecutorService chosen = selected;
        var jobs =
                List.of("product", "inventory", "pricing").stream()
                        .map(
                                path ->
                                        CompletableFuture.supplyAsync(
                                                () -> {
                                                    try {
                                                        var response =
                                                                client.send(
                                                                        java.net.http.HttpRequest
                                                                                .newBuilder(
                                                                                        java.net.URI
                                                                                                .create(
                                                                                                        mockBaseUrl
                                                                                                                + "/"
                                                                                                                + path))
                                                                                .timeout(
                                                                                        java.time
                                                                                                .Duration
                                                                                                .ofSeconds(
                                                                                                        5))
                                                                                .build(),
                                                                        java.net.http.HttpResponse
                                                                                .BodyHandlers
                                                                                .ofString());
                                                        if (response.statusCode() != 200)
                                                            throw new IllegalStateException(
                                                                    "upstream failure");
                                                        return response.body();
                                                    } catch (InterruptedException exception) {
                                                        Thread.currentThread().interrupt();
                                                        throw new CompletionException(exception);
                                                    } catch (java.io.IOException exception) {
                                                        throw new CompletionException(exception);
                                                    }
                                                },
                                                chosen))
                        .toList();
        return CompletableFuture.allOf(jobs.toArray(CompletableFuture[]::new))
                .thenApply(allDone -> jobs.stream().map(CompletableFuture::join).toList())
                .whenComplete(
                        (result, failure) -> {
                            if (chosen != executor) chosen.shutdown();
                        });
    }

    /**
     * Lab 04 pinning: {@code tasks} virtual threads each sleep {@code sleepMs} while holding their
     * <b>own</b> lock (no contention). With {@code synchronized} a JDK 21 virtual thread cannot
     * unmount while blocked inside the monitor, so it pins its carrier: elapsed ≈ ceil(tasks /
     * carriers) × sleepMs. With {@code ReentrantLock}, or on JDK 24+ (JEP 491), the threads unmount
     * and elapsed ≈ sleepMs.
     */
    @GetMapping("/threads/pinning")
    public Object pinning(
            @RequestParam(defaultValue = "synchronized") String mode,
            @RequestParam(defaultValue = "100") int tasks,
            @RequestParam(defaultValue = "50") int sleepMs)
            throws Exception {
        if (tasks < 1 || tasks > 10000 || sleepMs < 1 || sleepMs > 1000)
            throw new IllegalArgumentException("tasks 1..10000, sleepMs 1..1000");
        if (!mode.equals("synchronized") && !mode.equals("reentrant"))
            throw new IllegalArgumentException("mode synchronized|reentrant");
        ExecutorService virtualThreads;
        try {
            virtualThreads =
                    (ExecutorService)
                            Executors.class
                                    .getMethod("newVirtualThreadPerTaskExecutor")
                                    .invoke(null);
        } catch (ReflectiveOperationException exception) {
            throw new IllegalArgumentException("Virtual threads require Java 21+");
        }
        long startNanos = System.nanoTime();
        for (int taskIndex = 0; taskIndex < tasks; taskIndex++)
            virtualThreads.submit(
                    () -> {
                        try {
                            if (mode.equals("synchronized")) {
                                Object lock = new Object();
                                synchronized (lock) {
                                    Thread.sleep(sleepMs);
                                }
                            } else {
                                var lock = new java.util.concurrent.locks.ReentrantLock();
                                lock.lock();
                                try {
                                    Thread.sleep(sleepMs);
                                } finally {
                                    lock.unlock();
                                }
                            }
                        } catch (InterruptedException exception) {
                            Thread.currentThread().interrupt();
                        }
                        return null;
                    });
        virtualThreads.shutdown();
        if (!virtualThreads.awaitTermination(60, TimeUnit.SECONDS))
            throw new IllegalStateException("timeout");
        long elapsed = (System.nanoTime() - startNanos) / 1_000_000;
        String carriers =
                System.getProperty(
                        "jdk.virtualThreadScheduler.parallelism",
                        String.valueOf(Runtime.getRuntime().availableProcessors()));
        return Map.of(
                "mode",
                mode,
                "tasks",
                tasks,
                "sleepMs",
                sleepMs,
                "elapsedMs",
                elapsed,
                "carriers",
                carriers,
                "runtime",
                System.getProperty("java.version"));
    }

    @GetMapping("/threads/info")
    public Object threads() {
        return Map.of(
                "runtime",
                System.getProperty("java.version"),
                "thread",
                Thread.currentThread().getName(),
                "virtual",
                virtual());
    }

    private boolean virtual() {
        try {
            return (boolean) Thread.class.getMethod("isVirtual").invoke(Thread.currentThread());
        } catch (ReflectiveOperationException exception) {
            return false;
        }
    }

    @GetMapping("/cpu/{mode}")
    public Object cpu(
            @PathVariable String mode,
            @RequestParam(defaultValue = "100000") int count,
            @RequestParam(defaultValue = "100") int rounds,
            @RequestParam(defaultValue = "4") int workers) {
        return Experiments.cpu(count, rounds, mode.equals("sequential") ? 1 : workers, executor);
    }

    @GetMapping("/resources/stampede")
    public Object stampede(
            @RequestParam(defaultValue = "true") boolean single,
            @RequestParam(defaultValue = "32") int requests) {
        return Experiments.stampede(requests, single, executor);
    }

    @GetMapping("/resources/pool")
    public Object pool(
            @RequestParam(defaultValue = "32") int requests,
            @RequestParam(defaultValue = "5") int permits) {
        return Experiments.pool(requests, permits, executor);
    }

    @ExceptionHandler(IllegalArgumentException.class)
    @ResponseStatus(org.springframework.http.HttpStatus.BAD_REQUEST)
    public Object invalid(IllegalArgumentException exception) {
        return Map.of("error", exception.getMessage());
    }
}
