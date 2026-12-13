package de.backendlab.experiments;

import java.net.*;
import java.net.http.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.*;
import java.util.function.*;

/** Portable experiment kernels. Executors are owned by callers, not this class. */
public final class Experiments {
    private Experiments() {}

    public static Map<String, Object> reserve(
            String mode, int stock, int requests, Executor executor) {
        if (stock < 0 || requests < 1 || requests > 2000)
            throw new IllegalArgumentException("stock >= 0, requests 1..2000");
        AtomicInteger remaining = new AtomicInteger(stock), accepted = new AtomicInteger();
        Object lock = new Object();
        int[] unsafe = {stock};
        Runnable task =
                () -> {
                    boolean reserved;
                    switch (mode) {
                        case "unsafe":
                            int available = unsafe[0];
                            Thread.yield();
                            reserved = available > 0;
                            if (reserved) unsafe[0] = available - 1;
                            break;
                        case "lock":
                            synchronized (lock) {
                                reserved = remaining.get() > 0;
                                if (reserved) remaining.decrementAndGet();
                            }
                            break;
                        case "atomic":
                            int current;
                            do {
                                current = remaining.get();
                                if (current <= 0) break;
                            } while (!remaining.compareAndSet(current, current - 1));
                            reserved = current > 0;
                            break;
                        default:
                            throw new IllegalArgumentException("mode");
                    }
                    if (reserved) accepted.incrementAndGet();
                };
        var jobs = new ArrayList<CompletableFuture<Void>>();
        for (int requestIndex = 0; requestIndex < requests; requestIndex++)
            jobs.add(CompletableFuture.runAsync(task, executor));
        CompletableFuture.allOf(jobs.toArray(CompletableFuture[]::new)).join();
        int left = mode.equals("unsafe") ? unsafe[0] : remaining.get();
        return Map.of(
                "accepted",
                accepted.get(),
                "remaining",
                left,
                "correct",
                accepted.get() == Math.min(stock, requests)
                        && left == Math.max(0, stock - requests));
    }

    public static long work(int seed, int rounds) {
        long state = seed + 1;
        for (int round = 0; round < rounds; round++) {
            state ^= state << 13;
            state ^= state >>> 7;
            state ^= state << 17;
        }
        return state;
    }

    public static Map<String, Object> cpu(int count, int rounds, int workers, Executor executor) {
        if (count < 1
                || count > 100000
                || rounds < 1
                || rounds > 1000
                || workers < 1
                || workers > 32) throw new IllegalArgumentException("bounds");
        long start = System.nanoTime(), sum = 0;
        if (workers == 1) {
            for (int item = 0; item < count; item++) sum += work(item, rounds);
        } else {
            var jobs = new ArrayList<CompletableFuture<Long>>();
            for (int workerIndex = 0; workerIndex < workers; workerIndex++) {
                final int firstItem = workerIndex;
                jobs.add(
                        CompletableFuture.supplyAsync(
                                () -> {
                                    long partialSum = 0;
                                    for (int item = firstItem; item < count; item += workers)
                                        partialSum += work(item, rounds);
                                    return partialSum;
                                },
                                executor));
            }
            for (var job : jobs) sum += job.join();
        }
        return Map.of(
                "checksum",
                Long.toString(sum),
                "elapsedNs",
                System.nanoTime() - start,
                "processors",
                Runtime.getRuntime().availableProcessors());
    }

    public static CompletionStage<List<String>> io(
            HttpClient client, String url, String mode, Executor executor) {
        var paths = List.of("product", "inventory", "pricing");
        Function<String, HttpRequest> requestFor =
                path ->
                        HttpRequest.newBuilder(URI.create(url + "/" + path))
                                .timeout(java.time.Duration.ofSeconds(5))
                                .build();
        Function<HttpResponse<String>, String> bodyOf =
                response -> {
                    if (response.statusCode() != 200)
                        throw new IllegalStateException("upstream " + response.statusCode());
                    return response.body();
                };
        if (mode.equals("blocking")) {
            var result = new ArrayList<String>();
            for (String path : paths)
                try {
                    result.add(
                            bodyOf.apply(
                                    client.send(
                                            requestFor.apply(path),
                                            HttpResponse.BodyHandlers.ofString())));
                } catch (InterruptedException exception) {
                    Thread.currentThread().interrupt();
                    throw new CompletionException(exception);
                } catch (java.io.IOException exception) {
                    throw new CompletionException(exception);
                }
            return CompletableFuture.completedFuture(result);
        }
        if (mode.equals("sequential-async")) {
            CompletableFuture<List<String>> chain =
                    CompletableFuture.completedFuture(new ArrayList<>());
            for (String path : paths)
                chain =
                        chain.thenCompose(
                                list ->
                                        client.sendAsync(
                                                        requestFor.apply(path),
                                                        HttpResponse.BodyHandlers.ofString())
                                                .thenApply(
                                                        response -> {
                                                            list.add(bodyOf.apply(response));
                                                            return list;
                                                        }));
            return chain;
        }
        if (!mode.equals("concurrent")) throw new IllegalArgumentException("mode");
        var jobs =
                paths.stream()
                        .map(
                                path ->
                                        client.sendAsync(
                                                        requestFor.apply(path),
                                                        HttpResponse.BodyHandlers.ofString())
                                                .thenApply(bodyOf))
                        .toList();
        return CompletableFuture.allOf(jobs.toArray(CompletableFuture[]::new))
                .thenApply(allDone -> jobs.stream().map(CompletableFuture::join).toList());
    }

    public static Map<String, Object> stampede(int requests, boolean single, Executor executor) {
        if (requests < 1 || requests > 100) throw new IllegalArgumentException("requests 1..100");
        AtomicInteger loads = new AtomicInteger();
        Object lock = new Object();
        AtomicReference<String> cache = new AtomicReference<>();
        var jobs = new ArrayList<CompletableFuture<Void>>();
        Runnable load =
                () -> {
                    loads.incrementAndGet();
                    try {
                        Thread.sleep(20);
                    } catch (InterruptedException exception) {
                        Thread.currentThread().interrupt();
                        throw new CompletionException(exception);
                    }
                    cache.set("product");
                };
        for (int requestIndex = 0; requestIndex < requests; requestIndex++)
            jobs.add(
                    CompletableFuture.runAsync(
                            () -> {
                                if (cache.get() == null) {
                                    if (single) {
                                        synchronized (lock) {
                                            if (cache.get() == null) load.run();
                                        }
                                    } else load.run();
                                }
                            },
                            executor));
        CompletableFuture.allOf(jobs.toArray(CompletableFuture[]::new)).join();
        return Map.of("loads", loads.get(), "requests", requests);
    }

    public static Map<String, Object> pool(int requests, int permits, Executor executor) {
        if (requests < 1 || requests > 100 || permits < 1 || permits > 50)
            throw new IllegalArgumentException("bounds");
        Semaphore gate = new Semaphore(permits);
        AtomicInteger active = new AtomicInteger(),
                peak = new AtomicInteger(),
                rejected = new AtomicInteger();
        var jobs = new ArrayList<CompletableFuture<Void>>();
        for (int requestIndex = 0; requestIndex < requests; requestIndex++)
            jobs.add(
                    CompletableFuture.runAsync(
                            () -> {
                                try {
                                    if (!gate.tryAcquire(100, TimeUnit.MILLISECONDS)) {
                                        rejected.incrementAndGet();
                                        return;
                                    }
                                    try {
                                        peak.accumulateAndGet(active.incrementAndGet(), Math::max);
                                        Thread.sleep(30);
                                    } finally {
                                        active.decrementAndGet();
                                        gate.release();
                                    }
                                } catch (InterruptedException exception) {
                                    Thread.currentThread().interrupt();
                                    throw new CompletionException(exception);
                                }
                            },
                            executor));
        CompletableFuture.allOf(jobs.toArray(CompletableFuture[]::new)).join();
        return Map.of("peak", peak.get(), "rejected", rejected.get(), "permits", permits);
    }
}
