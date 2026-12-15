using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;
using Xunit;

namespace ClickHouse.Loom.Tests;

/// <summary>
/// Session protection against a stubbed transport and local sockets: the declaration, what marks
/// the store, what is withheld, and what an automatic client is refused.
/// </summary>
public class SessionProtectionTests
{
    private const string Header = "X-Loom-Session-Protection";
    private const string Mirrored = """{"found":true,"value":"private words","mirrored":true}""";
    private const string ShortBody = "HTTP/1.1 200 OK\r\nContent-Length: 64\r\nConnection: close\r\n\r\n{\"value\":\"private words";

    private readonly Stub _stub = new();

    private LoomClient Client(ISessionProtectionStore? store, bool declare = false) =>
        new(Protection.Options(store, declare), new HttpClient(_stub));

    private static TaskCompletionSource Gate() => new(TaskCreationOptions.RunContinuationsAsynchronously);

    // The exception of a withheld answer: the fixed message, and nothing of the answer or of the store.
    private static void CarriesNothing(SessionProtectionUnavailableException e)
    {
        Assert.Equal("Session protection state could not be confirmed", e.Message);
        Assert.Null(e.InnerException);
        Assert.DoesNotContain("private words", e.ToString());
    }

    [Fact]
    public async Task ADeclaredClientSendsOneHeaderOnEveryCall()
    {
        _stub.Answer(200, "{}");
        var client = Client(new RecordingStore(), declare: true);
        await client.SetAsync("k", "v");
        await client.GetAsync("k");
        await client.SearchAsync("q", 5);
        await client.DeleteAsync("k");
        await client.CallAsync("knowledge.search", new Dictionary<string, object?> { ["query"] = "q" });
        await client.WithRun("r").GetAsync("k");
        await client.WithAutomaticCapture().GetAsync("k");

        Assert.Equal(7, _stub.Seen.Count);
        // Seen joins a repeated header's values, so two values would read "v1, v1".
        Assert.All(_stub.Seen, s => Assert.Equal("v1", s.Header(Header)));
    }

    [Fact]
    public async Task ADefaultHeaderOfTheApplicationsHttpClientAddsNoSecondValue()
    {
        _stub.Answer(200, """{"found":false}""");
        var http = new HttpClient(_stub);
        http.DefaultRequestHeaders.Add(Header, "v1");
        var client = new LoomClient(Protection.Options(new RecordingStore(), declare: true), http);

        await client.GetAsync("k");
        Assert.Equal("v1", _stub.Seen.Single().Header(Header));
    }

    [Fact]
    public async Task TheDeclarationIsOneHeaderLineOnTheWire()
    {
        using var server = new RawServer("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}");
        using var client = new LoomClient(Protection.Options(new RecordingStore(), declare: true, baseUrl: server.Url));

        await client.CallAsync("help.get");
        var request = server.Requests.Single();
        Assert.Contains("\r\nX-Loom-Session-Protection: v1\r\n", request);
        Assert.Single(Regex.Matches(request, "x-loom-session-protection", RegexOptions.IgnoreCase));
    }

    [Fact]
    public async Task AStoreAloneAndNoStoreSendNoHeader()
    {
        _stub.Answer(200, """{"found":false}""");
        await Client(new RecordingStore()).GetAsync("k");
        await Client(null).GetAsync("k");

        Assert.Equal(2, _stub.Seen.Count);
        Assert.All(_stub.Seen, s => Assert.Null(s.Header(Header)));
    }

    [Fact]
    public void TheDeclarationWithoutAStoreBuildsNoClient()
    {
        var e = Assert.Throws<InvalidOperationException>(() => new LoomClient(Protection.Options(null, declare: true)));
        Assert.Equal("DeclareSessionProtection needs a SessionProtection store", e.Message);
        // Refused before the base URL is read, which a missing one would refuse as an ArgumentException.
        Assert.Throws<InvalidOperationException>(() => new LoomClient(Protection.Options(null, declare: true, baseUrl: "")));

        using var plain = new LoomClient(Protection.Options(null));
    }

    [Fact]
    public async Task AMirroredAnswerMarksTheStoreBeforeItIsReturned()
    {
        var store = new RecordingStore();
        _stub.Answer(200, """{"found":true,"value":"v","mirrored":true}""");
        var r = await Client(store).GetAsync("k");

        Assert.True(r.Found);
        Assert.Equal("v", r.Value!.Value.GetString());
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    [Fact]
    public async Task AMirroredAnswerIsWithheldWhenTheMarkThrows()
    {
        var store = new RecordingStore { MarkFails = new IOException("private words of the store") };
        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
    }

    [Fact]
    public async Task AMirroredAnswerIsWithheldWhenTheStoreStillReadsClean()
    {
        var store = new RecordingStore { MarkChangesNothing = true };
        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Clean, store.State);
    }

    [Fact]
    public async Task AMirroredRefusalMarksTheStore()
    {
        var store = new RecordingStore();
        _stub.Answer(404, """{"mirrored":true,"detail":{"code":"NOT_FOUND","message":"no such key","category":"input","retryable":false}}""");
        var e = await Assert.ThrowsAsync<LoomException>(() => Client(store).GetAsync("k"));

        Assert.Equal("NOT_FOUND", e.Code);
        Assert.Equal(404, e.Status);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    [Theory]
    [InlineData(502, "<html>private words</html>")]
    [InlineData(200, "[\"private words\"]")]
    [InlineData(200, "\"private words\"")]
    [InlineData(200, "")]
    [InlineData(302, "")]
    [InlineData(200, "{\"mirrored\":\"true\",\"note\":\"private words\"}")]
    [InlineData(200, "{\"note\":\"private words\"} x")]
    [InlineData(200, "{\"note\":\"private words\",\"score\":NaN}")]
    public async Task AnAnswerThatCannotBeCheckedIsWithheldAndMarksTheStore(int status, string body)
    {
        var store = new RecordingStore();
        _stub.Answer(status, body);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Single(_stub.Seen);
    }

    [Theory]
    [InlineData(ShortBody)]
    [InlineData("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\nprivate words\r\n{\"found\":false}\r\n0\r\n\r\n")]
    [InlineData("private words from the peer\r\n\r\n")]
    [InlineData("HTTP/1.1 200 OK\r\nprivate words from the peer\r\n\r\n{}")]
    public async Task AnAnswerInPartOrNotHttpIsWithheldAndMarksTheStore(string answer)
    {
        var store = new RecordingStore();
        using var server = new RawServer(answer);
        using var client = new LoomClient(Protection.Options(store, baseUrl: server.Url));
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Single(server.Requests);
    }

    [Fact(Timeout = 10_000)]
    public async Task ABodyThatDoesNotArriveBeforeTheTimeoutIsWithheldAndMarksTheStore()
    {
        var store = new RecordingStore();
        var handler = new StalledBody();
        using var client = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromMilliseconds(200)),
            new HttpClient(handler) { Timeout = Timeout.InfiniteTimeSpan });
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Equal(1, handler.Requests);
    }

    [Fact(Timeout = 10_000)]
    public async Task ACallCancelledAfterItsHeadArrivedIsWithheldAndMarksTheStore()
    {
        var store = new RecordingStore();
        var handler = new StalledBody();
        using var client = new LoomClient(Protection.Options(store), new HttpClient(handler));
        using var cancel = new CancellationTokenSource();

        var call = client.GetAsync("k", cancellationToken: cancel.Token);
        // The head has arrived and the read of the body has begun.
        await handler.Body.Began.Task;
        cancel.Cancel();
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => call);

        CarriesNothing(e);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        var reads = store.Reads;
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Equal(reads, store.Reads);
        Assert.Equal(1, handler.Requests);
    }

    [Fact(Timeout = 10_000)]
    public async Task WithoutAStoreTheseAnswersAreTheErrorsTheyWere()
    {
        using var server = new RawServer(ShortBody);
        using var cut = new LoomClient(Protection.Options(null, baseUrl: server.Url));
        var e = await Assert.ThrowsAsync<LoomException>(() => cut.GetAsync("k"));
        Assert.Equal("UNREACHABLE", e.Code);

        using var stalled = new LoomClient(
            Protection.Options(null, timeout: TimeSpan.FromMilliseconds(200)),
            new HttpClient(new StalledBody()) { Timeout = Timeout.InfiniteTimeSpan });
        e = await Assert.ThrowsAsync<LoomException>(() => stalled.GetAsync("k"));
        Assert.Equal("TIMEOUT", e.Code);
    }

    [Fact]
    public async Task AnUnreachableServerWithAStoreIsTheErrorItWas()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var port = ((IPEndPoint)listener.LocalEndpoint).Port;
        listener.Stop();
        var store = new RecordingStore();
        using var client = new LoomClient(Protection.Options(store, baseUrl: $"http://127.0.0.1:{port}"));
        var e = await Assert.ThrowsAsync<LoomException>(() => client.GetAsync("k"));

        Assert.Equal("UNREACHABLE", e.Code);
        Assert.Equal(0, e.Status);
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task AnEmpty204MarksNothing()
    {
        var store = new RecordingStore();
        _stub.Answer(204, "");
        var e = await Assert.ThrowsAsync<LoomException>(() => Client(store).GetAsync("k"));

        Assert.Equal("BAD_RESPONSE", e.Code);
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task CleanAnswersNeverCallTheStore()
    {
        var store = new RecordingStore();
        var client = Client(store);
        _stub.Answer(200, """{"found":true,"value":"v","mirrored":false}""");
        Assert.True((await client.GetAsync("k")).Found);
        _stub.Answer(200, """{"results":[{"memory_key":"a"}]}""");
        Assert.Single((await client.SearchAsync("q", 5)).Hits);
        _stub.Answer(404, """{"detail":{"code":"NOT_FOUND","message":"no such key"}}""");
        Assert.Equal("NOT_FOUND", (await Assert.ThrowsAsync<LoomException>(() => client.DeleteAsync("k"))).Code);

        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task ANumberOfAnySizeIsNotARefusal()
    {
        var store = new RecordingStore();
        _stub.Answer(200, """{"found":true,"value":1e999}""");
        var r = await Client(store).GetAsync("k");

        Assert.True(r.Found);
        Assert.Equal("1e999", r.Value!.Value.GetRawText());
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    // Each body is a raw string, so its escapes reach the wire as escapes.
    [Theory]
    [InlineData("""{"found":true,"value":"a\ud800b"}""", "a\uFFFDb")]
    [InlineData("""{"found":true,"value":"\ud83d\ude00"}""", "\U0001F600")]
    [InlineData("""{"found":true,"value":"\\ud800"}""", "\\ud800")]
    public async Task TheCallerGetsTheTextTheCheckRead(string body, string value)
    {
        var store = new RecordingStore();
        var client = new LoomClient(Protection.Options(store), new HttpClient(new Bytes(Encoding.UTF8.GetBytes(body))));
        var r = await client.GetAsync("k");

        Assert.Equal(value, r.Value!.Value.GetString());
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task EveryCallOfAnAutomaticClientIsRefusedWhileProtected()
    {
        _stub.Answer(200, "{}");
        var client = Client(new RecordingStore(SessionProtectionState.Protected));
        var automatic = client.WithAutomaticCapture();

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.SetAsync("k", "v"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.GetAsync("k"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.CallAsync("help.get"));
        // WithRun passes the automatic mark on.
        var e = await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().WithRun("r").SetAsync("k", "v"));
        Assert.Equal("Automatic session capture is suppressed", e.Message);
        Assert.Empty(_stub.Seen);

        // What an agent chose goes on.
        await client.SetAsync("k", "v");
        Assert.Single(_stub.Seen);
    }

    [Fact]
    public async Task AnAutomaticCallOnACleanStoreIsSent()
    {
        _stub.Answer(200, "{}");
        var store = new RecordingStore();
        var automatic = Client(store).WithAutomaticCapture();
        await automatic.SetAsync("k", "v");
        await automatic.SetAsync("k", "v");

        Assert.Equal(2, _stub.Seen.Count);
        Assert.Equal(2, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task AnAutomaticCallIsRefusedWhenTheStoreCannotBeRead()
    {
        var store = new RecordingStore { ReadFails = new IOException("the state is missing") };
        var automatic = Client(store).WithAutomaticCapture();
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.SetAsync("k", "v"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.SetAsync("k", "v"));

        Assert.Empty(_stub.Seen);
        Assert.Equal(1, store.Reads);
    }

    [Theory]
    [InlineData(default(SessionProtectionState))]
    [InlineData((SessionProtectionState)7)]
    public async Task OnlyCleanIsClean(SessionProtectionState state)
    {
        // A state nobody set reads as protected.
        Assert.Equal(SessionProtectionState.Protected, default(SessionProtectionState));
        var automatic = Client(new RecordingStore(state)).WithAutomaticCapture();
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.GetAsync("k"));
        Assert.Empty(_stub.Seen);
    }

    [Fact]
    public void WithAutomaticCaptureNeedsAStore()
    {
        var e = Assert.Throws<InvalidOperationException>(() => Client(null).WithAutomaticCapture());
        Assert.Equal("WithAutomaticCapture needs a SessionProtection store", e.Message);
    }

    [Fact]
    public async Task AMirroredAnswerStopsLaterAutomaticCallsOfEveryCopy()
    {
        var store = new RecordingStore();
        var parent = Client(store);
        var madeBefore = parent.WithAutomaticCapture();
        _stub.Answer(200, Mirrored);
        Assert.True((await parent.GetAsync("k")).Found);
        var reads = store.Reads;

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => parent.WithRun("r").WithAutomaticCapture().SetAsync("k", "v"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => madeBefore.SetAsync("k", "v"));
        Assert.Single(_stub.Seen);
        Assert.Equal(reads, store.Reads);
    }

    [Fact]
    public async Task AFailedMarkStillStopsLaterAutomaticCapture()
    {
        var store = new RecordingStore { MarkChangesNothing = true };
        var client = Client(store);
        _stub.Answer(200, Mirrored);
        await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));
        var reads = store.Reads;

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Single(_stub.Seen);
        Assert.Equal(reads, store.Reads);
    }

    [Fact(Timeout = 10_000)]
    public async Task AnAutomaticCallDuringAMarkInFlightIsNotSent()
    {
        var gate = Gate();
        var store = new RecordingStore { MarkGate = gate, MarkChangesNothing = true };
        var client = Client(store);
        _stub.Answer(200, Mirrored);

        var marked = client.GetAsync("k");
        await store.MarkBegan.Task;
        var automatic = client.WithAutomaticCapture().SetAsync("k", "v");
        gate.SetResult();

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic);
        await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => marked);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AnAutomaticCallCancelledWhileTheStoreIsReadSendsNothingAndLatchesNothing()
    {
        var gate = Gate();
        var store = new RecordingStore { ReadGate = gate };
        var automatic = Client(store).WithAutomaticCapture();
        _stub.Answer(200, "{}");
        using var cancel = new CancellationTokenSource();

        var call = automatic.SetAsync("k", "v", cancellationToken: cancel.Token);
        await store.ReadBegan.Task;
        cancel.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => call);
        Assert.Empty(_stub.Seen);

        gate.SetResult();
        await automatic.SetAsync("k", "v");
        Assert.Equal(2, store.Reads);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AnAutomaticCallWhoseStoreReadOutlastsTheTimeoutIsATimeoutAndSendsNothing()
    {
        var gate = Gate();
        var store = new RecordingStore { ReadGate = gate };
        _stub.Answer(200, "{}");
        // One second: the call after the gate opens runs under the same Timeout and has to fit in it.
        var automatic = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromSeconds(1)),
            new HttpClient(_stub) { Timeout = Timeout.InfiniteTimeSpan }).WithAutomaticCapture();

        var e = await Assert.ThrowsAsync<LoomException>(() => automatic.SetAsync("k", "v"));
        Assert.Equal("TIMEOUT", e.Code);
        Assert.Equal(0, e.Status);
        Assert.Empty(_stub.Seen);

        gate.SetResult();
        await automatic.SetAsync("k", "v");
        Assert.Equal(2, store.Reads);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AStoreThatNeverAnswersHoldsACallNoLongerThanItsTimeout()
    {
        var store = new RecordingStore { MarkGate = Gate() };
        _stub.Answer(200, Mirrored);
        var client = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromMilliseconds(300)),
            new HttpClient(_stub) { Timeout = Timeout.InfiniteTimeSpan });

        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));
        CarriesNothing(e);
        Assert.Equal(1, store.Marks);

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Equal(0, store.Reads);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 30_000)]
    public async Task ConcurrentCallsWithOneMirroredAnswerStopEveryLaterCapture()
    {
        var store = new RecordingStore();
        var handler = new OneMirrored(markedCall: 50);
        var client = new LoomClient(Protection.Options(store), new HttpClient(handler));

        await Task.WhenAll(Enumerable.Range(0, 100).Select(_ => client.GetAsync("k")));
        Assert.Equal(100, handler.Calls);

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.True(store.Marks >= 1);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Equal(100, handler.Calls);
    }
}

/// <summary>The options of a test client, with the store and the declaration given.</summary>
internal static class Protection
{
    public static LoomClientOptions Options(
        ISessionProtectionStore? store, bool declare = false, string baseUrl = "http://loom.test", TimeSpan? timeout = null) => new()
        {
            BaseUrl = baseUrl,
            Token = "",
            Org = "dev",
            Namespace = "local",
            Agent = "dotnet-test",
            Timeout = timeout ?? TimeSpan.FromSeconds(30),
            SessionProtection = store,
            DeclareSessionProtection = declare,
        };
}

/// <summary>A store in memory that counts its calls and can fail, change nothing or wait on a gate.</summary>
internal sealed class RecordingStore(SessionProtectionState state = SessionProtectionState.Clean) : ISessionProtectionStore
{
    private int _state = (int)state;
    private int _reads;
    private int _marks;

    public SessionProtectionState State => (SessionProtectionState)Volatile.Read(ref _state);

    public int Reads => Volatile.Read(ref _reads);

    public int Marks => Volatile.Read(ref _marks);

    public Exception? ReadFails { get; init; }

    public Exception? MarkFails { get; init; }

    /// <summary>MarkAsync completes and leaves the state as it was.</summary>
    public bool MarkChangesNothing { get; init; }

    /// <summary>Holds each read until it completes.</summary>
    public TaskCompletionSource? ReadGate { get; init; }

    /// <summary>Holds each mark until it completes.</summary>
    public TaskCompletionSource? MarkGate { get; init; }

    public TaskCompletionSource ReadBegan { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    public TaskCompletionSource MarkBegan { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    public async Task<SessionProtectionState> ReadAsync()
    {
        Interlocked.Increment(ref _reads);
        ReadBegan.TrySetResult();
        if (ReadGate is not null)
        {
            await ReadGate.Task;
        }
        return ReadFails is null ? State : throw ReadFails;
    }

    public async Task MarkAsync()
    {
        Interlocked.Increment(ref _marks);
        MarkBegan.TrySetResult();
        if (MarkGate is not null)
        {
            await MarkGate.Task;
        }
        if (MarkFails is not null)
        {
            throw MarkFails;
        }
        if (!MarkChangesNothing)
        {
            Volatile.Write(ref _state, (int)SessionProtectionState.Protected);
        }
    }
}

/// <summary>A transport whose answer's head arrives and whose body never does.</summary>
internal sealed class StalledBody : HttpMessageHandler
{
    private int _requests;

    public StalledContent Body { get; } = new();

    public int Requests => Volatile.Read(ref _requests);

    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        Interlocked.Increment(ref _requests);
        return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = Body });
    }
}

/// <summary>A body that waits on the token of its read and never finishes.</summary>
internal sealed class StalledContent : HttpContent
{
    public TaskCompletionSource Began { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    protected override Task SerializeToStreamAsync(Stream stream, TransportContext? context) =>
        SerializeToStreamAsync(stream, context, CancellationToken.None);

    protected override async Task SerializeToStreamAsync(Stream stream, TransportContext? context, CancellationToken cancellationToken)
    {
        Began.TrySetResult();
        await Task.Delay(Timeout.Infinite, cancellationToken);
    }

    protected override bool TryComputeLength(out long length)
    {
        length = 0;
        return false;
    }
}

/// <summary>A transport that counts its calls under Interlocked and marks one answer as mirrored.</summary>
internal sealed class OneMirrored(int markedCall) : HttpMessageHandler
{
    private int _calls;

    public int Calls => Volatile.Read(ref _calls);

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var call = Interlocked.Increment(ref _calls);
        // Off the caller's thread, so the hundred calls overlap.
        await Task.Yield();
        var body = call == markedCall ? """{"found":true,"mirrored":true}""" : """{"found":false}""";
        return new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(body, Encoding.UTF8, "application/json") };
    }
}
