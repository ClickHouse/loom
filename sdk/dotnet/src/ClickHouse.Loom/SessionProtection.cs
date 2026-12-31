using System.Text.Json;

namespace ClickHouse.Loom;

/// <summary>
/// Where an application keeps whether one logical conversation has received mirrored content.
/// </summary>
/// <remarks>
/// The application owns the store and gives the same store to every client of one logical
/// conversation. The client calls it without a lock, also from calls that run at the same time, so
/// the store is safe for concurrent use. The state only moves from clean to protected: the interface
/// has no reset. Neither method takes a <see cref="CancellationToken"/>: the client stops waiting at
/// the call's deadline, and the store bounds its own work. The client ships no store.
/// </remarks>
public interface ISessionProtectionStore
{
    /// <summary>The stored state.</summary>
    /// <remarks>
    /// Throws for a missing, damaged or unreadable state, and never answers
    /// <see cref="SessionProtectionState.Clean"/> for a state it did not find.
    /// </remarks>
    Task<SessionProtectionState> ReadAsync();

    /// <summary>Stores the protected state.</summary>
    /// <remarks>
    /// Completes only after the protected state is durably stored. The client calls it for every
    /// flagged answer and for every answer it cannot check, so it succeeds on a state that is
    /// already protected.
    /// </remarks>
    Task MarkAsync();
}

/// <summary>What an <see cref="ISessionProtectionStore"/> holds for one conversation.</summary>
/// <remarks>
/// <see cref="Protected"/> is the zero value, so a state nobody set never reads as clean.
/// </remarks>
public enum SessionProtectionState
{
    /// <summary>The conversation received mirrored content, or its state is not known.</summary>
    Protected = 0,

    /// <summary>The conversation has received no mirrored content.</summary>
    Clean = 1,
}

/// <summary>
/// The store could not confirm the protected state, or an answer could not be checked. The answer
/// is withheld; the exception carries nothing of it.
/// </summary>
public sealed class SessionProtectionUnavailableException : Exception
{
    internal SessionProtectionUnavailableException()
        : base("Session protection state could not be confirmed")
    {
    }
}

/// <summary>
/// A call of a <see cref="LoomClient.WithAutomaticCapture"/> client was not sent: the store does
/// not read <see cref="SessionProtectionState.Clean"/>, the store could not be read, at this call
/// or at an earlier one of the client or a copy of it, or the client or a copy of it marked the
/// store or withheld an answer before, whatever the store reads then.
/// </summary>
public sealed class AutomaticCaptureSuppressedException : Exception
{
    internal AutomaticCaptureSuppressedException()
        : base("Automatic session capture is suppressed")
    {
    }
}

/// <summary>
/// The bytes of one answer as its body is read. A write that would take them past the limit
/// throws, which fails the read.
/// </summary>
internal sealed class AnswerBuffer(long limit) : MemoryStream
{
    // MemoryStream sends a write of a span or of memory, and each asynchronous write, of a
    // derived type through this overload.
    public override void Write(byte[] buffer, int offset, int count)
    {
        Fits(count);
        base.Write(buffer, offset, count);
    }

    public override void WriteByte(byte value)
    {
        Fits(1);
        base.WriteByte(value);
    }

    private void Fits(int count)
    {
        if (count > limit - Length)
        {
            throw new IOException("The answer is over the limit of the HttpClient's response buffer");
        }
    }
}

/// <summary>The in-memory latch over one store. It only moves to protected.</summary>
internal sealed class SessionProtectionLatch
{
    private readonly ISessionProtectionStore _store;

    // Set before the store is called, so a send that starts while the store is written is refused.
    private volatile bool _tainted;

    internal SessionProtectionLatch(ISessionProtectionStore store) => _store = store;

    /// <summary>
    /// A task the client waits for no longer than the call's deadline. The task runs on by itself
    /// after the wait ends, and a fault in it is read here, so it is never an unobserved exception.
    /// </summary>
    private static T Watched<T>(T task)
        where T : Task
    {
        if (!task.IsCompleted)
        {
            _ = task.ContinueWith(
                static late => _ = late.Exception,
                CancellationToken.None,
                TaskContinuationOptions.OnlyOnFaulted | TaskContinuationOptions.ExecuteSynchronously,
                TaskScheduler.Default);
        }
        return task;
    }

    /// <summary>
    /// Whether an automatic send is refused. A store that reads anything but clean, or that cannot
    /// be read, latches; the store is not read again after that.
    /// </summary>
    internal async Task<bool> ProtectedAsync(CancellationToken deadline)
    {
        if (_tainted)
        {
            return true;
        }
        try
        {
            if (await Watched(_store.ReadAsync()).WaitAsync(deadline).ConfigureAwait(false) != SessionProtectionState.Clean)
            {
                _tainted = true;
            }
        }
        catch (Exception error) when (error is not OperationCanceledException || !deadline.IsCancellationRequested)
        {
            // Only cancellation of this call leaves the next call free to read again.
            _tainted = true;
        }
        return _tainted;
    }

    /// <summary>
    /// Latches, then asks the store to store and confirm the protected state. Every marked answer
    /// asks again: nothing is remembered as confirmed.
    /// </summary>
    internal async Task MarkAsync(CancellationToken deadline)
    {
        _tainted = true;
        if (await ResultOrNullAsync(ConfirmAsync(deadline)).ConfigureAwait(false) != SessionProtectionState.Protected)
        {
            throw new SessionProtectionUnavailableException();
        }
    }

    private async Task<SessionProtectionState> ConfirmAsync(CancellationToken deadline)
    {
        await Watched(_store.MarkAsync()).WaitAsync(deadline).ConfigureAwait(false);
        return await Watched(_store.ReadAsync()).WaitAsync(deadline).ConfigureAwait(false);
    }

    // Store and body readers can throw any exception, even before returning a task.
    // Inspect the outcome without passing private exception text to the caller.
    private static async ValueTask<T?> ResultOrNullAsync<T>(Task<T> operation) where T : struct
    {
        await ((Task)operation).ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
        return operation.IsCompletedSuccessfully ? operation.Result : null;
    }

    /// <summary>A marked or unreadable answer requires a confirmed mark before the call ends.</summary>
    internal async Task<JsonElement?> ObserveAsync(HttpContent content, int status, long limit, CancellationToken deadline)
    {
        var answer = await ResultOrNullAsync(CheckAsync(content, status, limit, deadline)).ConfigureAwait(false);
        if (answer is null || answer.Value.Marked)
        {
            await MarkAsync(deadline).ConfigureAwait(false);
        }
        return (answer ?? throw new SessionProtectionUnavailableException()).Envelope;
    }

    // A successful check can have no envelope. Only an empty 204 or 304 is read that way.
    private static async Task<(JsonElement? Envelope, bool Marked)> CheckAsync(
        HttpContent content, int status, long limit, CancellationToken deadline)
    {
        var held = new AnswerBuffer(limit);
        // End the wait at the deadline even when the content ignores its token.
        await Watched(content.CopyToAsync(held, deadline)).WaitAsync(deadline).ConfigureAwait(false);
        if (held.Length == 0 && status is 204 or 304)
        {
            return (null, false);
        }
        var envelope = SessionProtectionEnvelope.Decode(held.ToArray());
        if (envelope.ValueKind != JsonValueKind.Object)
        {
            throw new SessionProtectionUnavailableException();
        }
        return (envelope, SessionProtectionEnvelope.IsMarked(envelope));
    }
}
