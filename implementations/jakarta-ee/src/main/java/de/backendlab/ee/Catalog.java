package de.backendlab.ee;

import de.backendlab.cache.*;

import jakarta.annotation.*;
import jakarta.enterprise.concurrent.ManagedScheduledExecutorService;
import jakarta.enterprise.context.ApplicationScoped;

import java.sql.*;
import java.time.*;
import java.util.*;
import java.util.concurrent.*;

@ApplicationScoped
public class Catalog {
    private final ProductCache cache =
            CacheFactory.create(System.getenv().getOrDefault("LAB_CACHE_STRATEGY", "snapshot"));
    private ScheduledFuture<?> future;
    private boolean initialized;
    private Watermark watermark = Watermark.empty();
    private final String sync = System.getenv().getOrDefault("LAB_SYNC_STRATEGY", "journal");

    @Resource(lookup = "java:comp/DefaultManagedScheduledExecutorService")
    ManagedScheduledExecutorService timer;

    Connection connect() throws SQLException {
        return DriverManager.getConnection(
                System.getenv().getOrDefault("DB_URL", "jdbc:mysql://localhost:3306/backendlab"),
                System.getenv().getOrDefault("DB_USER", "lab"),
                System.getenv().getOrDefault("DB_PASSWORD", "local-lab-password"));
    }

    @PostConstruct
    public void start() {
        if (("unsafe".equals(System.getenv("LAB_CACHE_STRATEGY")) || sync.equals("watermark"))
                && !"true".equals(System.getenv("LAB_ENABLED")))
            throw new IllegalStateException("unsafe requires lab mode");
        try (var connection = connect();
                var statement = connection.createStatement()) {
            statement.execute(
                    "CREATE TABLE IF NOT EXISTS products(id BIGINT AUTO_INCREMENT PRIMARY KEY,name VARCHAR(255) NOT NULL,last_updated_time DATETIME(6) NULL)");
            try (var resultSet = statement.executeQuery("SELECT COUNT(*) FROM products")) {
                resultSet.next();
                if (resultSet.getLong(1) == 0) seed(connection);
            }
            refresh();
            future =
                    timer.scheduleWithFixedDelay(
                            () -> {
                                try {
                                    refresh();
                                } catch (Exception exception) {
                                    System.err.println(exception);
                                }
                            },
                            10,
                            10,
                            TimeUnit.SECONDS);
        } catch (SQLException exception) {
            throw new IllegalStateException(exception);
        }
    }

    private void seed(Connection connection) throws SQLException {
        connection.setAutoCommit(false);
        try (var statement =
                connection.prepareStatement("INSERT INTO products(id,name) VALUES(?,?)")) {
            for (int productId = 1; productId <= 100000; productId++) {
                statement.setInt(1, productId);
                statement.setString(2, "Product " + productId);
                statement.addBatch();
                if (productId % 1000 == 0) statement.executeBatch();
            }
            connection.commit();
        } catch (SQLException exception) {
            connection.rollback();
            throw exception;
        } finally {
            connection.setAutoCommit(true);
        }
    }

    private List<Product> rows(PreparedStatement statement) throws SQLException {
        try (var resultSet = statement.executeQuery()) {
            var list = new ArrayList<Product>();
            while (resultSet.next()) {
                var lastUpdated = resultSet.getObject(3, LocalDateTime.class);
                list.add(
                        new Product(
                                resultSet.getLong(1),
                                resultSet.getString(2),
                                lastUpdated == null
                                        ? null
                                        : lastUpdated.toInstant(ZoneOffset.UTC)));
            }
            return list;
        }
    }

    public synchronized void refresh() {
        try (var connection = connect()) {
            connection.setTransactionIsolation(Connection.TRANSACTION_REPEATABLE_READ);
            connection.setAutoCommit(false);
            try {
                if (!initialized || sync.equals("full")) {
                    try (var statement =
                            connection.prepareStatement(
                                    "SELECT id,name,last_updated_time FROM products")) {
                        var all = rows(statement);
                        cache.replaceAll(all);
                        watermark = Watermark.empty().advance(all);
                    }
                    if (sync.equals("journal")) {
                        var seen = journal(connection, false);
                        ack(connection, seen.keySet());
                    }
                } else if (sync.equals("watermark")) {
                    try (var statement =
                            connection.prepareStatement(
                                    "SELECT id,name,last_updated_time FROM products WHERE id>? OR last_updated_time>=?")) {
                        statement.setLong(1, watermark.id());
                        statement.setObject(
                                2, LocalDateTime.ofInstant(watermark.timestamp(), ZoneOffset.UTC));
                        var changes = rows(statement);
                        cache.apply(Changes.upsert(changes));
                        watermark = watermark.advance(changes);
                    }
                } else if (sync.equals("journal")) {
                    var events = journal(connection, true);
                    var ids = new HashSet<>(events.values());
                    var upserts = new ArrayList<Product>();
                    var deletes = new HashSet<Long>();
                    try (var statement =
                            connection.prepareStatement(
                                    "SELECT id,name,last_updated_time FROM products WHERE id=?")) {
                        for (long id : ids) {
                            statement.setLong(1, id);
                            var found = rows(statement);
                            if (found.isEmpty()) deletes.add(id);
                            else upserts.add(found.get(0));
                        }
                    }
                    cache.apply(new Changes(upserts, deletes));
                    ack(connection, events.keySet());
                } else throw new IllegalArgumentException("sync strategy");
                connection.commit();
                initialized = true;
            } catch (Exception exception) {
                connection.rollback();
                throw exception;
            }
        } catch (SQLException exception) {
            throw new IllegalStateException(exception);
        }
    }

    private Map<Long, Long> journal(Connection connection, boolean bounded) throws SQLException {
        var result = new LinkedHashMap<Long, Long>();
        try (var statement =
                        connection.prepareStatement(
                                "SELECT change_id,product_id FROM product_changes ORDER BY change_id"
                                        + (bounded ? " LIMIT 1000" : ""));
                var resultSet = statement.executeQuery()) {
            while (resultSet.next()) result.put(resultSet.getLong(1), resultSet.getLong(2));
        }
        return result;
    }

    private void ack(Connection connection, Collection<Long> ids) throws SQLException {
        try (var statement =
                connection.prepareStatement("DELETE FROM product_changes WHERE change_id=?")) {
            int batched = 0;
            for (long id : ids) {
                statement.setLong(1, id);
                statement.addBatch();
                if (++batched % 1000 == 0) statement.executeBatch();
            }
            statement.executeBatch();
        }
    }

    public long create(String name) {
        try (var connection = connect();
                var statement =
                        connection.prepareStatement(
                                "INSERT INTO products(name,last_updated_time) VALUES(?,NULL)",
                                Statement.RETURN_GENERATED_KEYS)) {
            statement.setString(1, name);
            statement.executeUpdate();
            try (var keys = statement.getGeneratedKeys()) {
                keys.next();
                return keys.getLong(1);
            }
        } catch (SQLException exception) {
            throw new IllegalStateException(exception);
        }
    }

    public boolean rename(long id, String name) {
        try (var connection = connect();
                var statement =
                        connection.prepareStatement(
                                "UPDATE products SET name=?,last_updated_time=UTC_TIMESTAMP(6) WHERE id=?")) {
            statement.setString(1, name);
            statement.setLong(2, id);
            return statement.executeUpdate() > 0;
        } catch (SQLException exception) {
            throw new IllegalStateException(exception);
        }
    }

    public boolean delete(long id) {
        try (var connection = connect();
                var statement = connection.prepareStatement("DELETE FROM products WHERE id=?")) {
            statement.setLong(1, id);
            return statement.executeUpdate() > 0;
        } catch (SQLException exception) {
            throw new IllegalStateException(exception);
        }
    }

    public ProductPage page(int page, int size, String search) {
        return cache.page(page, size, search);
    }

    public Product get(long id) {
        return cache.get(id).orElseThrow(jakarta.ws.rs.NotFoundException::new);
    }

    public int size() {
        return cache.size();
    }

    public String sync() {
        return sync;
    }

    @PreDestroy
    public void close() {
        if (future != null) future.cancel(false);
    }
}
