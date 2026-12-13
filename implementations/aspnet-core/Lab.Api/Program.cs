using System.Collections.Concurrent;
using System.Collections.Immutable;
using MySqlConnector;
using StackExchange.Redis;
using Microsoft.Extensions.Caching.Memory;
using OpenTelemetry.Metrics;
using OpenTelemetry.Trace;
using OpenTelemetry.Resources;
var builder = WebApplication.CreateBuilder(args);
builder.Services.AddSingleton<Catalog>();
builder.Services.AddSingleton<PriceService>();
builder.Services.AddSingleton<OutboxSignal>();
builder.Services.AddHostedService<OutboxDispatcher>();
builder.Services.AddHostedService<RefreshWorker>();
builder.Services.AddHttpClient();
builder.Services.AddScoped<RequestData>();
builder.Services.AddSingleton<SharedData>();
// Lab 06: a scoped service captured by a singleton. Resolved from the root provider on first use; in Development
// (ValidateScopes=true) this throws "Cannot resolve scoped service from root provider", in Production it silently
// creates one RequestContext that lives forever (captive dependency).
builder.Services.AddScoped<RequestContext>();
builder.Services.AddSingleton<CaptiveHolder>(serviceProvider => new CaptiveHolder(serviceProvider.GetRequiredService<RequestContext>()));
builder.Services.AddSingleton<RedisLab>();
builder.Services.AddSingleton<SingletonUserHolder>();
builder.Services.AddScoped<RequestUserHolder>();
builder.Services.AddTransient<OwnedResource>();
if (!string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OTEL_EXPORTER_OTLP_ENDPOINT")))
{
    builder.Services.AddOpenTelemetry()
        .ConfigureResource(resource => resource.AddService("backendlab-dotnet"))
        .WithTracing(tracing => tracing
            .AddAspNetCoreInstrumentation()
            .AddHttpClientInstrumentation()
            .AddOtlpExporter())
        .WithMetrics(metrics => metrics
            .AddAspNetCoreInstrumentation()
            .AddHttpClientInstrumentation()
            .AddOtlpExporter());
}
var app = builder.Build();
var catalog = app.Services.GetRequiredService<Catalog>();
await catalog.Initialize();
if (Environment.GetEnvironmentVariable("LAB_ENABLED") == "true") await PriceService.EnsureSchema();
app.MapGet("/api/products", (int? page, int? size, string? search) =>
{
    int pageNumber = page ?? 1, pageSize = size ?? 10;
    if (pageNumber < 1 || pageSize < 1 || pageSize > 100) return Results.BadRequest();
    var matches = catalog.Read().Where(product => product.Name.Contains(search ?? "", StringComparison.OrdinalIgnoreCase)).OrderBy(product => product.Id).ToArray();
    return Results.Ok(new { page = pageNumber, size = pageSize, total = matches.Length, items = matches.Skip((int)Math.Min((long)(pageNumber - 1) * pageSize, matches.Length)).Take(pageSize) });
});
app.MapGet("/api/products/{id:long}", (long id) => catalog.Get(id) is Product product ? Results.Ok(product) : Results.NotFound());
app.MapPost("/api/products", async (NameRequest req) =>
{
    if (!Valid(req)) return Results.BadRequest();
    long id = await catalog.Create(req.Name.Trim());
    return Results.Created($"/api/products/{id}", new { id, cacheVisibility = "after refresh" });
});
app.MapPut("/api/products/{id:long}", async (long id, NameRequest req) =>
{
    if (!Valid(req)) return Results.BadRequest();
    return await catalog.Rename(id, req.Name.Trim()) ? Results.NoContent() : Results.NotFound();
});
app.MapDelete("/api/products/{id:long}", async (long id) => await catalog.Delete(id) ? Results.NoContent() : Results.NotFound());
app.MapGet("/api/cache/status", () => new { count = catalog.Read().Length, sync = catalog.Sync });
if (Environment.GetEnvironmentVariable("LAB_ENABLED") == "true")
{
    app.MapPost("/lab/cache/refresh", async () =>
    {
        await catalog.Refresh();
        return Results.Ok();
    });
    app.MapPost("/lab/concurrency/reserve", (string? mode, int? stock, int? requests) => Lab.Reserve(mode ?? "atomic", stock ?? 1000, requests ?? 2000));
    app.MapGet("/lab/cpu/{mode}", (string mode, int? count, int? rounds, int? workers) => Lab.Cpu(count ?? 100000, rounds ?? 100, mode == "sequential" ? 1 : workers ?? 4));
    app.MapGet("/lab/io/{mode}", async (string mode, IHttpClientFactory factory, CancellationToken ct) =>
    {
        var client = factory.CreateClient();
        client.Timeout = TimeSpan.FromSeconds(5);
        var url = Environment.GetEnvironmentVariable("LAB_MOCK_URL") ?? "http://localhost:8090";
        var paths = new[] { "product", "inventory", "pricing" };
        if (mode == "concurrent") return await Task.WhenAll(paths.Select(path => client.GetStringAsync(url + "/" + path, ct)));
        var result = new List<string>();
        foreach (var path in paths)
        {
            if (mode == "blocking" || mode == "sync-over-async")
            {
                result.Add(client.GetStringAsync(url + "/" + path, ct).GetAwaiter().GetResult());
            }
            else
            {
                result.Add(await client.GetStringAsync(url + "/" + path, ct));
            }
        }
        return result.ToArray();
    });
    app.MapGet("/lab/threads/info", () => new { runtime = Environment.Version.ToString(), processors = Environment.ProcessorCount, threadPool = ThreadPool.ThreadCount });
    app.MapGet("/lab/di/instances", (string? mode, IServiceProvider services) => mode == "request" ? new { id = services.GetRequiredService<RequestData>().Id, count = 100000 } : new { id = services.GetRequiredService<SharedData>().Id, count = 100000 });
    app.MapGet("/lab/resources/stampede", async (bool? single, int? requests) => await Lab.Stampede(single ?? true, requests ?? 32));
    app.MapGet("/lab/resources/pool", async (int? requests, int? permits) => await Lab.Pool(requests ?? 32, permits ?? 5));
    app.MapPost("/lab/events/price-change", async (PriceService prices, long? id, long? cents, string? mode, bool? rollback, bool? failAudit) =>
    {
        var priceMode = mode ?? "event";
        if ((id ?? 1) < 1 || (cents ?? 100) < 0 || priceMode is not ("direct" or "event")) return Results.BadRequest(new { error = "mode direct|event" });
        try
        {
            await prices.Change(id ?? 1, cents ?? 100, priceMode, rollback == true, failAudit == true);
            return Results.Ok(new { id = id ?? 1, cents = cents ?? 100, mode = priceMode });
        }
        catch (RolledBackException exception)
        {
            return Results.Problem(exception.Message, statusCode: 500);
        }
    });
    app.MapGet("/lab/events/state", async (PriceService prices, long? id) => Results.Ok(await prices.State(id ?? 1)));
    app.MapGet("/lab/di/captive", (string? mode, CaptiveHolder holder, IServiceProvider services) => (mode ?? "captured") switch { "captured" => Results.Ok(new { mode = "captured", id = holder.Captured }), "scoped" => Results.Ok(new { mode = "scoped", id = services.GetRequiredService<RequestContext>().Id }), _ => Results.BadRequest(new { error = "mode captured|scoped" }) });
    app.MapGet("/lab/di/mutable", async (string? mode, string? user, int? delayMs, SingletonUserHolder singleton, RequestUserHolder scoped) =>
    {
        if (user is null || (delayMs ?? 5) is < 0 or > 100) return Results.BadRequest(new { error = "user required, delayMs 0..100" });
        IUserHolder? holder = (mode ?? "singleton") switch { "singleton" => singleton, "request" => scoped, _ => null };
        if (holder is null) return Results.BadRequest(new { error = "mode singleton|request" });
        holder.User = user;
        await Task.Delay(delayMs ?? 5);
        var seen = holder.User;
        return Results.Ok(new { mode = mode ?? "singleton", expected = user, actual = seen, correct = user == seen });
    });
    // Ownership as in a BackgroundService: resolving a disposable transient from the root provider makes the root its owner
    // (disposed only at application shutdown = a leak per call); a scope per unit of work disposes it at the end of the scope.
    app.MapGet("/lab/di/ownership", (string? mode, int? n) =>
    {
        int count = n ?? 100;
        if (count is < 1 or > 10000) return Results.BadRequest(new { error = "n 1..10000" });
        long createdBefore = Interlocked.Read(ref OwnedResource.Created), disposedBefore = Interlocked.Read(ref OwnedResource.Disposed);
        switch (mode ?? "root")
        {
            case "root":
                for (int iteration = 0; iteration < count; iteration++) app.Services.GetRequiredService<OwnedResource>();
                break;
            case "scope":
                for (int iteration = 0; iteration < count; iteration++)
                {
                    using var scope = app.Services.CreateScope();
                    scope.ServiceProvider.GetRequiredService<OwnedResource>();
                }
                break;
            default: return Results.BadRequest(new { error = "mode root|scope" });
        }
        return Results.Ok(new { mode = mode ?? "root", created = Interlocked.Read(ref OwnedResource.Created) - createdBefore, disposed = Interlocked.Read(ref OwnedResource.Disposed) - disposedBefore });
    });
    app.MapGet("/lab/resources/db", async (int? pool, int? ms) =>
    {
        int poolSize = pool ?? 5, sleepMillis = ms ?? 30;
        if (poolSize is not (5 or 20) || sleepMillis is < 1 or > 1000) return Results.BadRequest(new { error = "pool 5|20, ms 1..1000" });
        var stopwatch = System.Diagnostics.Stopwatch.StartNew();
        try
        {
            await using var connection = new MySqlConnection(Pools.For(poolSize));
            await connection.OpenAsync();
            var waitMs = stopwatch.Elapsed.TotalMilliseconds;
            await using var command = connection.CreateCommand();
            command.CommandText = "SELECT SLEEP(@s)";
            command.Parameters.AddWithValue("@s", sleepMillis / 1000.0);
            await command.ExecuteScalarAsync();
            return Results.Ok(new { pool = poolSize, waitMs });
        }
        catch (MySqlException exception)
        {
            return Results.Json(new { pool = poolSize, error = exception.Message }, statusCode: 503);
        }
    });
    app.MapGet("/lab/redis/product/{id:long}", (long id, string? mode, RedisLab redis) => redis.Product(id, mode ?? "distributed"));
    app.MapPost("/lab/redis/invalidate", async (long? id, RedisLab redis) => Results.Ok(new { invalidated = await redis.Db.KeyDeleteAsync($"lab:product:{id ?? 42}") }));
    app.MapPost("/lab/redis/reset", async (long? id, RedisLab redis) =>
    {
        long productId = id ?? 42;
        await redis.Db.KeyDeleteAsync(new RedisKey[] { $"lab:product:{productId}", $"lab:loads:{productId}", $"lab:lock:{productId}" });
        return Results.Ok(new { reset = productId });
    });
    app.MapPost("/lab/redis/lock-check", async (long? id, RedisLab redis) => Results.Ok(await redis.LockCheck(id ?? 42)));
    app.MapGet("/lab/redis/loads", async (long? id, RedisLab redis) =>
    {
        long productId = id ?? 42;
        var loadCount = await redis.Db.StringGetAsync($"lab:loads:{productId}");
        return Results.Ok(new { id = productId, loads = loadCount.IsNull ? 0 : (long)loadCount, fallbacks = Interlocked.Read(ref RedisLab.Fallbacks), client = "StackExchange.Redis", heartbeatMs = RedisLab.HeartbeatMs });
    });
}
app.Run();
static bool Valid(NameRequest? request) => request?.Name is { Length: > 0 and <= 255 } name && !string.IsNullOrWhiteSpace(name);
public sealed record NameRequest(string Name);
// ---- Lab 06: DI lifetimes ----------------------------------------------------------------------------------
public sealed class RequestContext
{
    public Guid Id { get; } = Guid.NewGuid();
}
public sealed class CaptiveHolder(RequestContext captured)
{
    public Guid Captured => captured.Id;
}
public interface IUserHolder
{
    string? User { get; set; }
}
public sealed class SingletonUserHolder : IUserHolder
{
    public string? User { get; set; }
}
public sealed class OwnedResource : IDisposable
{
    public static long Created, Disposed;
    public OwnedResource()
    {
        Interlocked.Increment(ref Created);
    }
    public void Dispose() => Interlocked.Increment(ref Disposed);
}
public sealed class RequestUserHolder : IUserHolder
{
    public string? User { get; set; }
}

// ---- Lab 08: two real MySqlConnector pools (5 / 20), 1 s wait for a free connection --------------------------
public static class Pools
{
    static readonly string ConnectionString = Environment.GetEnvironmentVariable("DB_CONNECTION") ?? "Server=localhost;Database=backendlab;User ID=lab;Password=local-lab-password";
    public static string For(int size) => $"{ConnectionString};Minimum Pool Size={size};Maximum Pool Size={size};Connection Timeout=1;Application Name=lab-pool-{size}";
}

// ---- Lab 08: Redis shared cache with StackExchange.Redis -----------------------------------------------------
// Same contract as the Spring (Lettuce) and Jakarta (Jedis) ports: cache-aside on lab:product:{id}, MySQL + 100 ms on a
// miss, 30 s TTL, lab:loads:{id} counts loads across instances; mode none | local (in-process single-flight) |
// distributed (SET NX PX lock). One multiplexed connection is shared by all requests (the client's design); it is
// created lazily, so editions without Redis never connect. Timeouts are 500 ms like the other ports (client default
// is 5 s); AbortOnConnectFail=false keeps reconnecting in the background instead of failing at startup.
// The lock is released with an atomic compare-and-delete script; remaining simplification: fixed lease, no fencing token.
public sealed class RedisLab
{
    public static long Fallbacks;
    // Delete the lock only if it still holds this caller's token (atomic in Redis).
    public const string ReleaseLock = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end";
    // Lock regression check, same as Spring and Jakarta: a stale owner must not delete the lock of the next owner.
    public async Task<object> LockCheck(long id)
    {
        RedisKey lockKey = $"lab:lockcheck:{id}";
        await Db.KeyDeleteAsync(lockKey);
        await Db.StringSetAsync(lockKey, "A", TimeSpan.FromMilliseconds(200), When.NotExists);
        await Task.Delay(300);
        bool secondOwnerAcquired = await Db.StringSetAsync(lockKey, "B", Lease, When.NotExists);
        long releasedByA = (long)await Db.ScriptEvaluateAsync(ReleaseLock, new[] { lockKey }, new RedisValue[] { "A" });
        string? holder = await Db.StringGetAsync(lockKey);
        long releasedByB = (long)await Db.ScriptEvaluateAsync(ReleaseLock, new[] { lockKey }, new RedisValue[] { "B" });
        return new { bAcquiredAfterExpiry = secondOwnerAcquired, staleOwnerDeleted = releasedByA, holderAfterStaleRelease = holder ?? "null", ownerDeleted = releasedByB, correct = secondOwnerAcquired && releasedByA == 0 && holder == "B" && releasedByB == 1 };
    }
    static readonly string ConnectionString = Environment.GetEnvironmentVariable("DB_CONNECTION") ?? "Server=localhost;Database=backendlab;User ID=lab;Password=local-lab-password";
    static readonly TimeSpan Ttl = TimeSpan.FromSeconds(30), Lease = TimeSpan.FromSeconds(3);
    // REDIS_HEARTBEAT_MS (Lab 08 experiment): the client evaluates command timeouts on its heartbeat (default 1000 ms).
    public static readonly int HeartbeatMs = int.TryParse(Environment.GetEnvironmentVariable("REDIS_HEARTBEAT_MS"), out var heartbeatMillis) ? heartbeatMillis : 1000;
    readonly Lazy<ConnectionMultiplexer> multiplexer = new(() => ConnectionMultiplexer.Connect(new ConfigurationOptions
    {
        EndPoints = { { Environment.GetEnvironmentVariable("REDIS_HOST") ?? "localhost", 6379 } },
        AbortOnConnectFail = false,
        ConnectTimeout = 500,
        SyncTimeout = 500,
        AsyncTimeout = 500,
        HeartbeatInterval = TimeSpan.FromMilliseconds(HeartbeatMs)
    }));
    readonly ConcurrentDictionary<string, Task<string>> inflight = new();
    readonly string instance = Environment.MachineName;
    public IDatabase Db => multiplexer.Value.GetDatabase();
    public async Task<IResult> Product(long id, string mode)
    {
        if (mode is not ("none" or "local" or "distributed")) return Results.BadRequest(new { error = "mode none|local|distributed" });
        var stopwatch = System.Diagnostics.Stopwatch.StartNew();
        string key = $"lab:product:{id}";
        try
        {
            string? value = await Db.StringGetAsync(key);
            string source = "redis";
            if (value is null)
            {
                source = "loaded-or-waited";
                value = mode switch { "none" => await Load(id, key), "local" => await Local(id, key), _ => await Distributed(id, key) };
            }
            return Results.Ok(new { value, source, instance, ms = stopwatch.Elapsed.TotalMilliseconds });
        }
        catch (Exception exception) when (exception is RedisException or TimeoutException)
        {
            // Fail open, as in the other ports: serve from MySQL without caching.
            Interlocked.Increment(ref Fallbacks);
            return Results.Ok(new { value = Json(id, await Name(id)), source = "db-fallback", instance, ms = stopwatch.Elapsed.TotalMilliseconds, error = exception.GetType().Name });
        }
    }
    static string Json(long id, string name) => System.Text.Json.JsonSerializer.Serialize(new { id, name });
    static async Task<string> Name(long id)
    {
        await using var connection = new MySqlConnection(ConnectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "SELECT name FROM products WHERE id=@id";
        command.Parameters.AddWithValue("@id", id);
        return (string)(await command.ExecuteScalarAsync())!;
    }
    async Task<string> Load(long id, string key)
    {
        await Db.StringIncrementAsync($"lab:loads:{id}");
        var json = Json(id, await Name(id));
        await Task.Delay(100);
        await Db.StringSetAsync(key, json, Ttl);
        return json;
    }
    async Task<string> Local(long id, string key)
    {
        var ownLoad = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        var leader = inflight.GetOrAdd(key, ownLoad.Task);
        if (leader != ownLoad.Task) return await leader;
        try
        {
            string? cachedValue = await Db.StringGetAsync(key);
            cachedValue ??= await Load(id, key);
            ownLoad.SetResult(cachedValue);
            return cachedValue;
        }
        catch (Exception exception)
        {
            ownLoad.SetException(exception);
            _ = ownLoad.Task.Exception;
            throw;
        }
        finally
        {
            inflight.TryRemove(new KeyValuePair<string, Task<string>>(key, ownLoad.Task));
        }
    }
    async Task<string> Distributed(long id, string key)
    {
        string lockKey = $"lab:lock:{id}";
        var deadline = DateTime.UtcNow + Lease;
        while (DateTime.UtcNow < deadline)
        {
            string token = $"{instance}-{Guid.NewGuid()}";
            if (await Db.StringSetAsync(lockKey, token, Lease, When.NotExists))
            {
                try
                {
                    string? cachedValue = await Db.StringGetAsync(key);
                    return cachedValue ?? await Load(id, key);
                }
                finally
                {
                    await Db.ScriptEvaluateAsync(ReleaseLock, new RedisKey[] { lockKey }, new RedisValue[] { token });
                }
            }
            await Task.Delay(10);
            string? valueAfterWait = await Db.StringGetAsync(key);
            if (valueAfterWait is not null) return valueAfterWait;
        }
        throw new InvalidOperationException("lock not acquired within lease");
    }
}

// ---- Lab 07: price change with a transactional outbox ------------------------------------------------------------
// direct: price + audit in one MySQL transaction.
// event : price + outbox row in one transaction (the event is committed atomically with the state change);
//         OutboxDispatcher turns outbox rows into audit rows in a second transaction (at-least-once, here exactly-once
//         because the outbox row is deleted in the same transaction as the audit insert).
// rollback=true: the transaction is rolled back after the update -> neither price, audit nor outbox row persists.
public sealed class RolledBackException(string message) : Exception(message);
public sealed class OutboxSignal
{
    public readonly SemaphoreSlim Ready = new(0);
}
public sealed class PriceService(OutboxSignal signal)
{
    static readonly string ConnectionString = Environment.GetEnvironmentVariable("DB_CONNECTION") ?? "Server=localhost;Database=backendlab;User ID=lab;Password=local-lab-password";
    public static async Task EnsureSchema()
    {
        await using var connection = new MySqlConnection(ConnectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "CREATE TABLE IF NOT EXISTS lab_prices(product_id BIGINT PRIMARY KEY,cents BIGINT NOT NULL);CREATE TABLE IF NOT EXISTS lab_price_audit(id BIGINT AUTO_INCREMENT PRIMARY KEY,product_id BIGINT NOT NULL,cents BIGINT NOT NULL);CREATE TABLE IF NOT EXISTS lab_outbox(id BIGINT AUTO_INCREMENT PRIMARY KEY,product_id BIGINT NOT NULL,cents BIGINT NOT NULL,created DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6))";
        await command.ExecuteNonQueryAsync();
        // fail_remaining simulates a failing handler: the dispatcher leaves the row in the outbox and retries it on the next poll.
        command.CommandText = "ALTER TABLE lab_outbox ADD COLUMN fail_remaining INT NOT NULL DEFAULT 0";
        try
        {
            await command.ExecuteNonQueryAsync();
        }
        catch (MySqlException exception) when (exception.Number == 1060) {/* column exists */}
    }
    public async Task Change(long id, long cents, string mode, bool rollback, bool failAudit = false)
    {
        await using var connection = new MySqlConnection(ConnectionString);
        await connection.OpenAsync();
        await using var transaction = await connection.BeginTransactionAsync();
        await using var command = connection.CreateCommand();
        command.Transaction = transaction;
        command.CommandText = "INSERT INTO lab_prices(product_id,cents) VALUES(@id,@c) ON DUPLICATE KEY UPDATE cents=VALUES(cents)";
        command.Parameters.AddWithValue("@id", id);
        command.Parameters.AddWithValue("@c", cents);
        await command.ExecuteNonQueryAsync();
        if (mode == "direct" && failAudit)
        {
            await transaction.RollbackAsync();
            throw new RolledBackException("audit failed inside the transaction: price change rolled back");
        }
        command.CommandText = mode == "direct" ? "INSERT INTO lab_price_audit(product_id,cents) VALUES(@id,@c)" : "INSERT INTO lab_outbox(product_id,cents,fail_remaining) VALUES(@id,@c,@f)";
        command.Parameters.AddWithValue("@f", failAudit ? 2 : 0);
        await command.ExecuteNonQueryAsync();
        if (rollback)
        {
            await transaction.RollbackAsync();
            throw new RolledBackException("intentional rollback: price, audit and outbox row discarded");
        }
        await transaction.CommitAsync();
        if (mode == "event") signal.Ready.Release();
    }
    public async Task<object> State(long id)
    {
        await using var connection = new MySqlConnection(ConnectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "SELECT (SELECT COUNT(*) FROM lab_price_audit WHERE product_id=@id),(SELECT COALESCE(MAX(cents),-1) FROM lab_prices WHERE product_id=@id),(SELECT COUNT(*) FROM lab_outbox WHERE product_id=@id)";
        command.Parameters.AddWithValue("@id", id);
        await using var reader = await command.ExecuteReaderAsync();
        await reader.ReadAsync();
        return new { id, auditCount = reader.GetInt64(0), cents = reader.GetInt64(1), outboxPending = reader.GetInt64(2) };
    }
    public static async Task<int> DispatchBatch()
    {
        await using var connection = new MySqlConnection(ConnectionString);
        await connection.OpenAsync();
        await using var transaction = await connection.BeginTransactionAsync();
        await using var command = connection.CreateCommand();
        command.Transaction = transaction;
        command.CommandText = "SELECT id,product_id,cents,fail_remaining FROM lab_outbox ORDER BY id LIMIT 500 FOR UPDATE SKIP LOCKED";
        var outboxRows = new List<(long Id, long ProductId, long Cents, int FailRemaining)>();
        await using (var reader = await command.ExecuteReaderAsync())
        {
            while (await reader.ReadAsync()) outboxRows.Add((reader.GetInt64(0), reader.GetInt64(1), reader.GetInt64(2), reader.GetInt32(3)));
        }
        var failing = outboxRows.Where(row => row.FailRemaining > 0).ToList();
        var rows = outboxRows.Where(row => row.FailRemaining == 0).ToList();
        if (failing.Count > 0)
        {
            command.CommandText = "UPDATE lab_outbox SET fail_remaining=fail_remaining-1 WHERE id IN (" + string.Join(",", failing.Select(row => row.Id)) + ")";
            await command.ExecuteNonQueryAsync();
        }
        if (rows.Count == 0)
        {
            await transaction.CommitAsync();
            return 0;
        }   // failing rows stay and are retried on the next poll
        command.CommandText = "INSERT INTO lab_price_audit(product_id,cents) VALUES " + string.Join(",", rows.Select(row => $"({row.ProductId},{row.Cents})"));
        await command.ExecuteNonQueryAsync();
        command.CommandText = "DELETE FROM lab_outbox WHERE id IN (" + string.Join(",", rows.Select(row => row.Id)) + ")";
        await command.ExecuteNonQueryAsync();
        await transaction.CommitAsync();
        return rows.Count;
    }
}
public sealed class OutboxDispatcher(OutboxSignal signal, ILogger<OutboxDispatcher> log) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        if (Environment.GetEnvironmentVariable("LAB_ENABLED") != "true") return;
        while (!stoppingToken.IsCancellationRequested)
        {
            await signal.Ready.WaitAsync(TimeSpan.FromSeconds(1), stoppingToken);   // wake on commit, or poll every second (crash recovery)
            try
            {
                while (await PriceService.DispatchBatch() > 0) { }
            }
            catch (Exception exception)
            {
                log.LogError(exception, "outbox dispatch failed");
            }
        }
    }
}

public sealed record Product(long Id, string Name, DateTime? LastUpdatedTime);
public sealed class Catalog
{
    private readonly string connectionString = Environment.GetEnvironmentVariable("DB_CONNECTION") ?? "Server=localhost;Database=backendlab;User ID=lab;Password=local-lab-password";
    public string Sync { get; } = Environment.GetEnvironmentVariable("LAB_SYNC_STRATEGY") ?? "journal";
    private bool initialized;
    private long markId;
    private DateTime markTime = new(1970, 1, 1);
    private readonly string mode = Environment.GetEnvironmentVariable("LAB_CACHE_STRATEGY") ?? "snapshot";
    private readonly object gate = new();
    private readonly SemaphoreSlim refreshGate = new(1);
    private Dictionary<long, Product> map = new();
    private ConcurrentDictionary<long, Product> concurrent = new();
    private readonly MemoryCache library = new(new MemoryCacheOptions());
    private readonly ConcurrentDictionary<long, byte> keys = new();
    private ImmutableDictionary<long, Product> snapshot = ImmutableDictionary<long, Product>.Empty;
    public Product[] Read()
    {
        if (mode == "library") return keys.Keys.Select(id => library.Get<Product>(id)).OfType<Product>().ToArray();
        if (mode == "snapshot") return Volatile.Read(ref snapshot).Values.ToArray();
        if (mode == "concurrent") return concurrent.Values.ToArray();
        if (mode == "unsafe") return map.Values.ToArray();
        lock (gate) return map.Values.ToArray();
    }
    public Product? Get(long id)
    {
        if (mode == "library") return library.Get<Product>(id);
        if (mode == "snapshot") return Volatile.Read(ref snapshot).GetValueOrDefault(id);
        if (mode == "concurrent") return concurrent.GetValueOrDefault(id);
        if (mode == "unsafe") return map.GetValueOrDefault(id);
        lock (gate) return map.GetValueOrDefault(id);
    }
    public async Task<long> Create(string name)
    {
        await using var connection = new MySqlConnection(connectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "INSERT INTO products(name,last_updated_time) VALUES(@name,NULL)";
        command.Parameters.AddWithValue("@name", name);
        await command.ExecuteNonQueryAsync();
        return command.LastInsertedId;
    }
    public async Task<bool> Rename(long id, string name)
    {
        await using var connection = new MySqlConnection(connectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "UPDATE products SET name=@name,last_updated_time=UTC_TIMESTAMP(6) WHERE id=@id";
        command.Parameters.AddWithValue("@name", name);
        command.Parameters.AddWithValue("@id", id);
        return await command.ExecuteNonQueryAsync() > 0;
    }
    public async Task<bool> Delete(long id)
    {
        await using var connection = new MySqlConnection(connectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "DELETE FROM products WHERE id=@id";
        command.Parameters.AddWithValue("@id", id);
        return await command.ExecuteNonQueryAsync() > 0;
    }
    public async Task Initialize()
    {
        if ((mode == "unsafe" || Sync == "watermark") && Environment.GetEnvironmentVariable("LAB_ENABLED") != "true") throw new InvalidOperationException("lab required");
        await using var connection = new MySqlConnection(connectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "CREATE TABLE IF NOT EXISTS products(id BIGINT AUTO_INCREMENT PRIMARY KEY,name VARCHAR(255) NOT NULL,last_updated_time DATETIME(6) NULL)";
        await command.ExecuteNonQueryAsync();
        command.CommandText = "SELECT COUNT(*) FROM products";
        if (Convert.ToInt64(await command.ExecuteScalarAsync()) == 0)
        {
            await using var transaction = await connection.BeginTransactionAsync();
            command.Transaction = transaction;
            for (int firstId = 1; firstId <= 100000; firstId += 1000)
            {
                command.CommandText = "INSERT INTO products(id,name) VALUES " + string.Join(",", Enumerable.Range(firstId, 1000).Select(productId => $"({productId},'Product {productId}')"));
                await command.ExecuteNonQueryAsync();
            }
            await transaction.CommitAsync();
        }
        await Refresh();
    }
    private async Task<List<Product>> Rows(MySqlCommand command)
    {
        var result = new List<Product>();
        await using var reader = await command.ExecuteReaderAsync();
        while (await reader.ReadAsync()) result.Add(new(reader.GetInt64(0), reader.GetString(1), reader.IsDBNull(2) ? null : reader.GetDateTime(2)));
        return result;
    }
    private void Advance(IEnumerable<Product> rows)
    {
        foreach (var product in rows)
        {
            markId = Math.Max(markId, product.Id);
            if (product.LastUpdatedTime is DateTime updatedTime && updatedTime > markTime) markTime = updatedTime;
        }
    }
    private void Apply(List<Product> upserts, HashSet<long> deletes, bool replace)
    {
        if (mode == "library")
        {
            if (replace)
            {
                foreach (long id in keys.Keys) library.Remove(id);
                keys.Clear();
            }
            foreach (long id in deletes)
            {
                library.Remove(id);
                keys.TryRemove(id, out _);
            }
            foreach (var product in upserts)
            {
                library.Set(product.Id, product);
                keys[product.Id] = 0;
            }
            return;
        }
        if (mode == "snapshot")
        {
            var builder = replace ? ImmutableDictionary.CreateBuilder<long, Product>() : Volatile.Read(ref snapshot).ToBuilder();
            foreach (long id in deletes) builder.Remove(id);
            foreach (var product in upserts) builder[product.Id] = product;
            Interlocked.Exchange(ref snapshot, builder.ToImmutable());
            return;
        }
        if (mode == "concurrent")
        {
            if (replace) concurrent.Clear();
            foreach (long id in deletes) concurrent.TryRemove(id, out _);
            foreach (var product in upserts) concurrent[product.Id] = product;
            return;
        }
        void Update()
        {
            if (replace) map.Clear();
            foreach (long id in deletes) map.Remove(id);
            foreach (var product in upserts) map[product.Id] = product;
        }
        if (mode == "unsafe")
        {
            Update();
        }
        else if (mode == "synchronized")
        {
            lock (gate) Update();
        }
        else
        {
            throw new InvalidOperationException("unknown cache strategy");
        }
    }
    public async Task Refresh()
    {
        await refreshGate.WaitAsync();
        try
        {
            await using var connection = new MySqlConnection(connectionString);
            await connection.OpenAsync();
            await using var transaction = await connection.BeginTransactionAsync(System.Data.IsolationLevel.RepeatableRead);
            await using var command = connection.CreateCommand();
            command.Transaction = transaction;
            var events = new List<(long Change, long Product)>();
            async Task ReadEvents(bool bounded)
            {
                command.Parameters.Clear();
                command.CommandText = "SELECT change_id,product_id FROM product_changes ORDER BY change_id" + (bounded ? " LIMIT 1000" : "");
                await using var reader = await command.ExecuteReaderAsync();
                while (await reader.ReadAsync()) events.Add((reader.GetInt64(0), reader.GetInt64(1)));
            }
            if (!initialized || Sync == "full")
            {
                command.CommandText = "SELECT id,name,last_updated_time FROM products";
                var allProducts = await Rows(command);
                Apply(allProducts, new(), true);
                Advance(allProducts);
                if (Sync == "journal") await ReadEvents(false);
            }
            else if (Sync == "watermark")
            {
                command.CommandText = "SELECT id,name,last_updated_time FROM products WHERE id>@id OR last_updated_time>=@time";
                command.Parameters.AddWithValue("@id", markId);
                command.Parameters.AddWithValue("@time", markTime);
                var changes = await Rows(command);
                Apply(changes, new(), false);
                Advance(changes);
            }
            else if (Sync == "journal")
            {
                await ReadEvents(true);
                var upserts = new List<Product>();
                var deletes = new HashSet<long>();
                foreach (long id in events.Select(changeEvent => changeEvent.Product).Distinct())
                {
                    command.Parameters.Clear();
                    command.CommandText = "SELECT id,name,last_updated_time FROM products WHERE id=@id";
                    command.Parameters.AddWithValue("@id", id);
                    var found = await Rows(command);
                    if (found.Count == 0)
                    {
                        deletes.Add(id);
                    }
                    else
                    {
                        upserts.Add(found[0]);
                    }
                }
                Apply(upserts, deletes, false);
            }
            else throw new InvalidOperationException("sync strategy");
            foreach (var batch in events.Chunk(1000))
            {
                command.Parameters.Clear();
                command.CommandText = "DELETE FROM product_changes WHERE change_id IN (" + string.Join(",", batch.Select(changeEvent => changeEvent.Change.ToString(System.Globalization.CultureInfo.InvariantCulture))) + ")";
                await command.ExecuteNonQueryAsync();
            }
            await transaction.CommitAsync();
            initialized = true;
        }
        finally
        {
            refreshGate.Release();
        }
    }

}
public sealed class RefreshWorker(Catalog cache, ILogger<RefreshWorker> log) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        using var timer = new PeriodicTimer(TimeSpan.FromSeconds(10));
        while (await timer.WaitForNextTickAsync(stoppingToken))
        {
            try
            {
                await cache.Refresh();
            }
            catch (Exception exception)
            {
                log.LogError(exception, "refresh failed");
            }
        }
    }
}
public sealed class RequestData
{
    private readonly string[] data = Enumerable.Range(1, 100000).Select(productNumber => $"Product {productNumber}").ToArray();
    public Guid Id { get; } = Guid.NewGuid();
}
public sealed class SharedData
{
    private readonly string[] data = Enumerable.Range(1, 100000).Select(productNumber => $"Product {productNumber}").ToArray();
    public Guid Id { get; } = Guid.NewGuid();
}
public static class Lab
{
    public static object Reserve(string mode, int stock, int requests)
    {
        if (stock < 0 || requests < 1 || requests > 2000) throw new ArgumentException();
        int remaining = stock, accepted = 0;
        object gate = new();
        Parallel.For(0, requests, requestIndex =>
        {
            bool reserved = false;
            if (mode == "unsafe")
            {
                int observedStock = remaining;
                Thread.Yield();
                if (observedStock > 0)
                {
                    remaining = observedStock - 1;
                    reserved = true;
                }
            }
            else if (mode == "lock")
            {
                lock (gate)
                {
                    if (remaining > 0)
                    {
                        remaining--;
                        reserved = true;
                    }
                }
            }
            else if (mode == "atomic")
            {
                int observedStock;
                do
                {
                    observedStock = Volatile.Read(ref remaining);
                    if (observedStock <= 0) break;
                } while (Interlocked.CompareExchange(ref remaining, observedStock - 1, observedStock) != observedStock);
                reserved = observedStock > 0;
            }
            else throw new ArgumentException();
            if (reserved) Interlocked.Increment(ref accepted);
        });
        return new { accepted, remaining, correct = accepted == Math.Min(stock, requests) && remaining == Math.Max(0, stock - requests) };
    }
    public static long Work(int seed, int rounds)
    {
        unchecked
        {
            ulong state = (ulong)seed + 1;
            for (int round = 0; round < rounds; round++)
            {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
            }
            return (long)state;
        }
    }
    public static object Cpu(int count, int rounds, int workers)
    {
        if (count < 1 || count > 100000 || rounds < 1 || rounds > 1000 || workers < 1 || workers > 32) throw new ArgumentException();
        var stopwatch = System.Diagnostics.Stopwatch.StartNew();
        long sum = 0;
        Parallel.For(0, workers, new ParallelOptions { MaxDegreeOfParallelism = workers }, workerIndex =>
        {
            long local = 0;
            unchecked
            {
                for (int itemIndex = workerIndex; itemIndex < count; itemIndex += workers) local += Work(itemIndex, rounds);
            }
            Interlocked.Add(ref sum, local);
        });
        return new { checksum = sum.ToString(), elapsedNs = stopwatch.Elapsed.TotalNanoseconds, processors = Environment.ProcessorCount };
    }
    public static async Task<object> Stampede(bool single, int requests)
    {
        if (requests < 1 || requests > 100) throw new ArgumentException();
        int loads = 0;
        string? value = null;
        using var gate = new SemaphoreSlim(1);
        async Task Load()
        {
            Interlocked.Increment(ref loads);
            await Task.Delay(20);
            Volatile.Write(ref value, "product");
        }
        await Task.WhenAll(Enumerable.Range(0, requests).Select(async _ =>
        {
            if (Volatile.Read(ref value) != null) return;
            if (single)
            {
                await gate.WaitAsync();
                try
                {
                    if (value == null) await Load();
                }
                finally
                {
                    gate.Release();
                }
            }
            else await Load();
        }));
        return new { loads, requests };
    }
    public static async Task<object> Pool(int requests, int permits)
    {
        if (requests < 1 || requests > 100 || permits < 1 || permits > 50) throw new ArgumentException();
        using var gate = new SemaphoreSlim(permits);
        int active = 0, peak = 0, rejected = 0;
        object sync = new();
        await Task.WhenAll(Enumerable.Range(0, requests).Select(async _ =>
        {
            if (!await gate.WaitAsync(100))
            {
                Interlocked.Increment(ref rejected);
                return;
            }
            try
            {
                lock (sync)
                {
                    active++;
                    peak = Math.Max(peak, active);
                }
                await Task.Delay(30);
            }
            finally
            {
                lock (sync) active--;
                gate.Release();
            }
        }));
        return new { peak, rejected, permits };
    }
}
