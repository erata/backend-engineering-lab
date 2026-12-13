package de.backendlab.cache;

import static org.junit.jupiter.api.Assertions.*;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.util.*;
import java.util.concurrent.*;

class CacheContractTest {
    @ParameterizedTest
    @ValueSource(strings = {"unsafe", "synchronized", "concurrent", "snapshot", "caffeine"})
    void singleThreadContract(String strategy) {
        var cache = CacheFactory.create(strategy);
        cache.replaceAll(ProductGenerator.generate(100_000));
        assertEquals(100_000, cache.size());
        assertEquals(10, cache.page(1, 10, "").items().size());
        assertEquals(11, cache.page(2, 10, "").items().get(0).id());
        assertEquals(100_000, cache.page(10000, 10, "").items().get(9).id());
        assertTrue(cache.page(Integer.MAX_VALUE, 10, "").items().isEmpty());
        assertEquals(1, cache.page(1, 10, "PRODUCT 100000").total());
        var product = new Product(100001, "New", null);
        cache.apply(Changes.upsert(List.of(product)));
        assertEquals(product, cache.get(product.id()).orElseThrow());
        cache.apply(new Changes(List.of(new Product(1, "Renamed", null)), Set.of(2L)));
        assertEquals("Renamed", cache.get(1).orElseThrow().name());
        assertTrue(cache.get(2).isEmpty());
        assertEquals(100000, cache.size());
        assertThrows(IllegalArgumentException.class, () -> cache.page(0, 10, ""));
        assertThrows(IllegalArgumentException.class, () -> cache.page(1, 101, ""));
        assertThrows(
                UnsupportedOperationException.class, () -> cache.page(1, 10, "").items().clear());
    }

    @Test
    void unsafeIteratorFailsWithControlledWriter() throws Exception {
        var cache = new UnsafeCache();
        cache.replaceAll(ProductGenerator.generate(10));
        var iterator = cache.liveValues().iterator();
        iterator.next();
        try (var executor = Executors.newSingleThreadExecutor()) {
            executor.submit(
                            () ->
                                    cache.apply(
                                            Changes.upsert(
                                                    List.of(new Product(11, "Inserted", null)))))
                    .get(5, TimeUnit.SECONDS);
            // Future.get establishes happens-before. This is a controlled traversal/modification
            // failure,
            // not a claim that every concurrent HashMap traversal must throw.
            assertThrows(ConcurrentModificationException.class, iterator::next);
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"synchronized", "snapshot"})
    void atomicBatchPagesNeverMixGenerations(String strategy) throws Exception {
        var cache = CacheFactory.create(strategy);
        cache.replaceAll(generation(0));
        var start = new CountDownLatch(1);
        try (var pool = Executors.newFixedThreadPool(5)) {
            var writer =
                    pool.submit(
                            () -> {
                                start.await();
                                for (int version = 1; version <= 500; version++)
                                    cache.apply(Changes.upsert(generation(version)));
                                return null;
                            });
            var readers = new ArrayList<Future<?>>();
            for (int readerIndex = 0; readerIndex < 4; readerIndex++)
                readers.add(
                        pool.submit(
                                () -> {
                                    start.await();
                                    for (int iteration = 0; iteration < 500; iteration++) {
                                        var page = cache.page(1, 10, "");
                                        assertEquals(10, page.total());
                                        assertEquals(
                                                1,
                                                page.items().stream()
                                                        .map(Product::name)
                                                        .distinct()
                                                        .count());
                                    }
                                    return null;
                                }));
            start.countDown();
            writer.get(20, TimeUnit.SECONDS);
            for (var readerFuture : readers) readerFuture.get(20, TimeUnit.SECONDS);
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"concurrent", "caffeine"})
    void concurrentReadersAndWriterPreserveIndividualRecords(String strategy) throws Exception {
        var cache = CacheFactory.create(strategy);
        cache.replaceAll(generation(0));
        var start = new CountDownLatch(1);
        try (var pool = Executors.newFixedThreadPool(3)) {
            var writer =
                    pool.submit(
                            () -> {
                                start.await();
                                for (int version = 1; version <= 500; version++)
                                    cache.apply(Changes.upsert(generation(version)));
                                return null;
                            });
            var reader =
                    pool.submit(
                            () -> {
                                start.await();
                                for (int iteration = 0; iteration < 1000; iteration++) {
                                    var page = cache.page(1, 10, "");
                                    assertEquals(10, page.items().size());
                                    assertEquals(
                                            10,
                                            page.items().stream()
                                                    .map(Product::id)
                                                    .distinct()
                                                    .count());
                                }
                                return null;
                            });
            start.countDown();
            writer.get(20, TimeUnit.SECONDS);
            reader.get(20, TimeUnit.SECONDS);
            assertTrue(
                    cache.page(1, 10, "").items().stream()
                            .allMatch(product -> product.name().equals("v500")));
        }
    }

    static List<Product> generation(int version) {
        return java.util.stream.LongStream.rangeClosed(1, 10)
                .mapToObj(id -> new Product(id, "v" + version, null))
                .toList();
    }
}
