package de.backendlab.labs;

import com.zaxxer.hikari.*;

import jakarta.annotation.PreDestroy;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Profile;
import org.springframework.http.*;
import org.springframework.web.bind.annotation.*;

import java.sql.*;
import java.util.*;
import java.util.concurrent.*;

/**
 * Lab 08: a real JDBC connection pool under load. Two dedicated Hikari pools (5 and 20 connections,
 * 1 s acquisition timeout) run {@code SELECT SLEEP(ms)} so that each request holds a connection for
 * a known time. Capacity = pool size / hold time (5 / 30 ms ≈ 166 req/s, 20 / 30 ms ≈ 666 req/s).
 */
@Profile("lab")
@RestController
@RequestMapping("/lab/resources")
public class DbPoolController {
    private final Map<Integer, HikariDataSource> pools = new ConcurrentHashMap<>();
    private final String url, user, password;

    public DbPoolController(
            @Value("${spring.datasource.url}") String url,
            @Value("${spring.datasource.username}") String user,
            @Value("${spring.datasource.password}") String password) {
        this.url = url;
        this.user = user;
        this.password = password;
    }

    private HikariDataSource pool(int size) {
        if (size != 5 && size != 20) throw new IllegalArgumentException("pool 5|20");
        return pools.computeIfAbsent(
                size,
                poolSize -> {
                    var config = new HikariConfig();
                    config.setJdbcUrl(url);
                    config.setUsername(user);
                    config.setPassword(password);
                    config.setMaximumPoolSize(poolSize);
                    config.setMinimumIdle(poolSize);
                    config.setConnectionTimeout(1000);
                    config.setPoolName("lab-pool-" + poolSize);
                    return new HikariDataSource(config);
                });
    }

    @GetMapping("/db")
    public ResponseEntity<Map<String, Object>> db(
            @RequestParam(name = "pool", defaultValue = "5") int pool,
            @RequestParam(name = "ms", defaultValue = "30") int sleepMillis)
            throws SQLException {
        if (sleepMillis < 1 || sleepMillis > 1000) throw new IllegalArgumentException("ms 1..1000");
        var dataSource = pool(pool);
        long acquireStart = System.nanoTime();
        try (Connection connection = dataSource.getConnection()) {
            double waitMs = (System.nanoTime() - acquireStart) / 1e6;
            try (var statement = connection.prepareStatement("SELECT SLEEP(?)")) {
                statement.setDouble(1, sleepMillis / 1000.0);
                statement.execute();
            }
            var poolMetrics = dataSource.getHikariPoolMXBean();
            return ResponseEntity.ok(
                    Map.of(
                            "pool",
                            pool,
                            "waitMs",
                            waitMs,
                            "active",
                            poolMetrics.getActiveConnections(),
                            "waiting",
                            poolMetrics.getThreadsAwaitingConnection()));
        } catch (SQLTransientConnectionException exception) {
            return ResponseEntity.status(HttpStatus.SERVICE_UNAVAILABLE)
                    .body(Map.of("pool", pool, "error", "no connection within 1 s"));
        }
    }

    @ExceptionHandler(IllegalArgumentException.class)
    @ResponseStatus(HttpStatus.BAD_REQUEST)
    public Object invalid(IllegalArgumentException exception) {
        return Map.of("error", String.valueOf(exception.getMessage()));
    }

    @PreDestroy
    public void close() {
        pools.values().forEach(HikariDataSource::close);
    }
}
