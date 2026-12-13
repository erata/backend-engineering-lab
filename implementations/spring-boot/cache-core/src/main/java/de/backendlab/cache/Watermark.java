package de.backendlab.cache;

import java.time.Instant;
import java.util.Collection;

/** Teaching baseline only: max ID and inclusive max observed timestamp, not commit order. */
public record Watermark(long id, Instant timestamp) {
    public static Watermark empty() {
        return new Watermark(0, Instant.parse("1970-01-01T00:00:00Z"));
    }

    public Watermark advance(Collection<Product> products) {
        long nextId = id;
        Instant nextTime = timestamp;
        for (var product : products) {
            nextId = Math.max(nextId, product.id());
            if (product.lastUpdatedTime() != null && product.lastUpdatedTime().isAfter(nextTime))
                nextTime = product.lastUpdatedTime();
        }
        return new Watermark(nextId, nextTime);
    }
}
