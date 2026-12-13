package de.backendlab.cache;

import java.time.Instant;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

/** Dependency-free subset; not a substitute for Maven/JUnit/Testcontainers/JMH. */
public class OfflineChecks {
    static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    public static void main(String[] args) throws Exception {
        for (var cache :
                List.<ProductCache>of(
                        new UnsafeCache(),
                        new LockedCache(),
                        new ConcurrentCache(),
                        new SnapshotCache())) {
            cache.replaceAll(ProductGenerator.generate(100000));
            check(cache.size() == 100000, "startup");
            check(cache.page(2, 10, "").items().getFirst().id() == 11, "pagination");
            check(cache.page(1, 10, "PRODUCT 100000").total() == 1, "search");
            cache.apply(
                    new Changes(
                            List.of(
                                    new Product(100001, "New", null),
                                    new Product(1, "Renamed", null)),
                            Set.of(2L)));
            check(
                    cache.size() == 100000
                            && cache.get(100001).orElseThrow().lastUpdatedTime() == null
                            && cache.get(2).isEmpty()
                            && cache.get(1).orElseThrow().name().equals("Renamed"),
                    "changes");
            System.out.println("PASS sequential contract: " + cache.getClass().getSimpleName());
        }
        for (var cache : List.<ProductCache>of(new LockedCache(), new SnapshotCache())) {
            cache.replaceAll(generation(0));
            var start = new CountDownLatch(1);
            try (var pool = Executors.newFixedThreadPool(5)) {
                var writer =
                        pool.submit(
                                () -> {
                                    start.await();
                                    for (int version = 1; version <= 1000; version++)
                                        cache.apply(Changes.upsert(generation(version)));
                                    return null;
                                });
                var readers = new ArrayList<Future<?>>();
                for (int readerIndex = 0; readerIndex < 4; readerIndex++)
                    readers.add(
                            pool.submit(
                                    () -> {
                                        start.await();
                                        for (int iteration = 0; iteration < 1000; iteration++) {
                                            var page = cache.page(1, 10, "");
                                            check(
                                                    page.total() == 10
                                                            && page.items().stream()
                                                                            .map(Product::name)
                                                                            .distinct()
                                                                            .count()
                                                                    == 1,
                                                    "mixed page");
                                        }
                                        return null;
                                    }));
                start.countDown();
                writer.get(20, TimeUnit.SECONDS);
                for (var readerFuture : readers) readerFuture.get(20, TimeUnit.SECONDS);
            }
            System.out.println("PASS concurrent atomic page: " + cache.getClass().getSimpleName());
        }
        var cache = new ConcurrentCache();
        cache.replaceAll(generation(0));
        try (var pool = Executors.newFixedThreadPool(2)) {
            var writerTask =
                    pool.submit(
                            () -> {
                                for (int version = 1; version <= 1000; version++)
                                    cache.apply(Changes.upsert(generation(version)));
                            });
            var readerTask =
                    pool.submit(
                            () -> {
                                for (int iteration = 0; iteration < 1000; iteration++) {
                                    var page = cache.page(1, 10, "");
                                    check(
                                            page.items().size() == 10
                                                    && page.items().stream()
                                                                    .map(Product::id)
                                                                    .distinct()
                                                                    .count()
                                                            == 10,
                                            "weak view");
                                }
                            });
            writerTask.get(20, TimeUnit.SECONDS);
            readerTask.get(20, TimeUnit.SECONDS);
        }
        check(
                cache.page(1, 10, "").items().stream()
                        .allMatch(product -> product.name().equals("v1000")),
                "final generation");
        System.out.println("PASS concurrent map individual records and final state");
        var unsafe = new UnsafeCache();
        unsafe.replaceAll(generation(0));
        var iterator = unsafe.liveValues().iterator();
        iterator.next();
        try (var pool = Executors.newSingleThreadExecutor()) {
            pool.submit(() -> unsafe.apply(Changes.upsert(List.of(new Product(11, "New", null)))))
                    .get(5, TimeUnit.SECONDS);
        }
        try {
            iterator.next();
            throw new AssertionError("expected CME");
        } catch (ConcurrentModificationException expected) {
            System.out.println("PASS unsafe iterator: controlled modification detected");
        }
        var count = new int[] {0};
        var locked = new int[] {0};
        var lock = new Object();
        var atomic = new AtomicInteger();
        var barrier = new CyclicBarrier(2);
        try (var pool = Executors.newFixedThreadPool(2)) {
            Callable<Void> task =
                    () -> {
                        int valueBeforeWrite = count[0];
                        barrier.await(5, TimeUnit.SECONDS);
                        count[0] = valueBeforeWrite + 1;
                        atomic.incrementAndGet();
                        synchronized (lock) {
                            locked[0]++;
                        }
                        return null;
                    };
            var firstTask = pool.submit(task);
            var secondTask = pool.submit(task);
            firstTask.get(5, TimeUnit.SECONDS);
            secondTask.get(5, TimeUnit.SECONDS);
        }
        check(count[0] == 1 && locked[0] == 2 && atomic.get() == 2, "lost update");
        System.out.println("PASS controlled lost update: unsafe=1, locked=2, atomic=2");
        var watermark = new Watermark(100000, Instant.parse("2026-01-01T00:00:00Z"));
        var next = watermark.advance(List.of(new Product(100001, "New", null)));
        check(
                next.id() == 100001 && next.timestamp().equals(watermark.timestamp()),
                "null timestamp");
        System.out.println("PASS null timestamp watermark logic (no database)");
        System.out.println("All dependency-free checks passed on " + Runtime.version());
    }

    static List<Product> generation(int version) {
        return java.util.stream.LongStream.rangeClosed(1, 10)
                .mapToObj(id -> new Product(id, "v" + version, null))
                .toList();
    }
}
