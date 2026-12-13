using Xunit;
using System.Text.Json;
public class ExperimentTests
{
    [Theory]
    [InlineData("lock")]
    [InlineData("atomic")]
    public void StockInvariant(string mode)
    {
        var result = JsonSerializer.SerializeToElement(Lab.Reserve(mode, 100, 200));
        Assert.True(result.GetProperty("correct").GetBoolean());
    }
    [Fact]
    public void SameChecksum()
    {
        var sequentialResult = JsonSerializer.SerializeToElement(Lab.Cpu(10000, 100, 1));
        var parallelResult = JsonSerializer.SerializeToElement(Lab.Cpu(10000, 100, 4));
        Assert.Equal(sequentialResult.GetProperty("checksum").GetString(), parallelResult.GetProperty("checksum").GetString());
    }
    [Fact]
    public async Task SingleFlight()
    {
        var result = JsonSerializer.SerializeToElement(await Lab.Stampede(true, 32));
        Assert.Equal(1, result.GetProperty("loads").GetInt32());
    }
}
