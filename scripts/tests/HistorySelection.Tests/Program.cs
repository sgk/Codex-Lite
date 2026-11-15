using System.Reflection;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

var root = args.Single();
var source = File.ReadAllText(Path.Combine(root, "windows/CodexLite/MainWindow.xaml.cs"));
var tree = CSharpSyntaxTree.ParseText(source);
var names = new HashSet<string> { "RefreshMessagesAsync", "LoadMessagesForSelectionAsync", "AddLoadedMessagesAndPositionAsync" };
var methods = tree.GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>()
    .Where(method => names.Contains(method.Identifier.Text)).Select(method => method.ToFullString()).ToArray();
if (methods.Length != names.Count) throw new Exception("Missing actual history loading methods");
var stub = """
using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
public class ProjectDto { public string Id = ""; }
public class ChatDto { public string Id = ""; public string Title = ""; }
public class MessageDto { public string Id = ""; }
public class Page { public List<MessageDto> Messages = new(); public bool HasMoreBefore; public int TotalCount; }
public class FakeView { public double Opacity = 1; public bool IsHitTestVisible = true; }
public class ChatHistoryCacheEntry { public bool IsLoaded; public Task? LoadTask; public long LoadSelectionGeneration; public List<MessageDto> Messages = new(); public FakeView View = new(); }
public enum DispatcherPriority { Background, Render }
public enum Visibility { Visible, Hidden }
public class Label { public string Text = ""; public Visibility Visibility; }
public class DispatcherTimer { public TimeSpan Interval; public event EventHandler? Tick; public void Start() {} public void Stop() {} }
public static class Dispatcher {
  public static TaskCompletionSource Gate = NewGate(), RenderGate = CompletedGate();
  public static TaskCompletionSource NewGate() => new(TaskCreationOptions.RunContinuationsAsynchronously);
  public static TaskCompletionSource CompletedGate() { var gate=NewGate(); gate.SetResult(); return gate; }
  public static Task Yield(DispatcherPriority priority) => priority == DispatcherPriority.Render ? RenderGate.Task : Gate.Task;
}
public static class HistoryMessageMerge { public static void PrependMissing(List<MessageDto> target, IReadOnlyList<MessageDto> messages, Func<MessageDto, string> id, int index) { target.InsertRange(index, messages); } }
public class Client {
  public int Calls;
  public TaskCompletionSource<Page?> Next = NewGate();
  public static TaskCompletionSource<Page?> NewGate() => new(TaskCreationOptions.RunContinuationsAsynchronously);
  public Task<Page?> ListMessagePageAsync(string p, string c, int n, CancellationToken cancellationToken) { Calls++; return Next.Task; }
}
public class Scope : IDisposable { public void Dispose() {} }
public class Harness {
  public ProjectDto? _selectedProject;
  public ChatDto? _selectedChat;
  public long _selectionGeneration;
  public List<MessageDto> _messages = new();
  public FakeView ActiveMessagesList = new();
  public ChatHistoryCacheEntry? CurrentEntry;
  public Client _client = new();
  public bool _hasMoreOlderMessages;
  public int _messageTotalCount;
  public List<string> _runProgress = new();
  public Label StatusText = new(), ChatHistoryLoadingOverlay = new(), ChatHistoryLoadingText = new();
  public static TimeSpan InitialMessageLoadTimeout = TimeSpan.FromSeconds(5);
  public static TimeSpan InitialHistoryLayoutSettleDelay = TimeSpan.FromMilliseconds(1);
  public const int InitialMessagePageSize = 30;
  public const string HistorySpacerMessageId = "spacer";
  public TaskCompletionSource Composer = new(TaskCreationOptions.RunContinuationsAsynchronously);
  public int Positioned, Marked, SpacerUpdates;
  private Scope EnterUiPhase(string name) => new();
  private ChatHistoryCacheEntry? CurrentChatHistoryCache() => CurrentEntry;
  private void ActivateChatHistory(string p, string c) => throw new Exception("unexpected activation");
  private bool IsSelectionCurrent(long generation, string p, string c) => generation == _selectionGeneration && _selectedProject?.Id == p && _selectedChat?.Id == c;
  private void HideRunProgress() {}
  private void MarkSelectedConversationSeen() {}
  private void SetHistorySpacer() {}
  private void UpdateHistorySpacer() { SpacerUpdates++; }
  private void MarkCurrentChatHistoryLoaded() { CurrentEntry!.IsLoaded = true; Marked++; }
  private int LoadedHistoryMessageCount() => _messages.Count;
  private void UpdateCommandButtonState() {}
  private static string ShortError(Exception e) => e.Message;
  private static IEnumerable<MessageDto> OrderMessages(IEnumerable<MessageDto> messages) => messages;
  private void SetBusyMessage(string value) {}
  private void PositionHistoryAtEnd(FakeView view, IReadOnlyList<MessageDto> messages) { Positioned++; }
  private Task LoadComposerHistoryAsync(ProjectDto p, ChatDto c) => Composer.Task;
  public Task Refresh() => RefreshMessagesAsync();
  public void Select(ProjectDto p, ChatDto c, ChatHistoryCacheEntry entry, long generation) { _selectedProject=p; _selectedChat=c; _selectionGeneration=generation; CurrentEntry=entry; _messages=entry.Messages; ActiveMessagesList=entry.View; }
""" + string.Join("\n", methods) + "\n}";
var refs = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!).Split(Path.PathSeparator)
    .Select(path => MetadataReference.CreateFromFile(path));
var compilation = CSharpCompilation.Create("HistorySelectionHarness", [CSharpSyntaxTree.ParseText(stub)], refs,
    new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));
using var dll = new MemoryStream();
var result = compilation.Emit(dll);
if (!result.Success) throw new Exception(string.Join("\n", result.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error)));
var assembly = Assembly.Load(dll.ToArray());
dynamic New(string name) => Activator.CreateInstance(assembly.GetType(name)!)!;
var dispatcherType = assembly.GetType("Dispatcher")!;
void ResetYield() => dispatcherType.GetField("Gate")!.SetValue(null, dispatcherType.GetMethod("NewGate")!.Invoke(null, null));
void ReleaseYield() => ((TaskCompletionSource)dispatcherType.GetField("Gate")!.GetValue(null)!).SetResult();
void ResetRender() => dispatcherType.GetField("RenderGate")!.SetValue(null, dispatcherType.GetMethod("NewGate")!.Invoke(null, null));
void ReleaseRender() => ((TaskCompletionSource)dispatcherType.GetField("RenderGate")!.GetValue(null)!).SetResult();
async Task WaitUntil(Func<bool> condition)
{
    for (var i = 0; i < 200 && !condition(); i++) await Task.Delay(5);
    if (!condition()) throw new Exception("test state was not reached");
}
var checks = 0;
void Check(bool condition, string label) { if (!condition) throw new Exception(label); checks++; }
dynamic harness = New("Harness");
dynamic pa = New("ProjectDto"), pb = New("ProjectDto"), ca = New("ChatDto"), cb = New("ChatDto");
dynamic a = New("ChatHistoryCacheEntry"), b = New("ChatHistoryCacheEntry");
pa.Id = "pa"; pb.Id = "pb"; ca.Id = "a"; cb.Id = "b";
harness.Select(pa, ca, a, 1L);
ResetYield();
Task first = harness.Refresh();
harness.Select(pb, cb, b, 2L);
ReleaseYield();
await first;
Check(harness._client.Calls == 0 && harness.Marked == 0 && !b.IsLoaded, "switch before initial yield never starts or marks the other chat");

harness = New("Harness"); a = New("ChatHistoryCacheEntry"); b = New("ChatHistoryCacheEntry");
harness.Select(pa, ca, a, 3L);
ResetYield();
first = harness.Refresh();
ReleaseYield();
await WaitUntil(() => harness._client.Calls == 1);
harness._client.Next.SetResult(null);
await WaitUntil(() => harness.Positioned == 2);
harness.Select(pb, cb, b, 4L);
harness.Composer.SetResult();
await first;
Check(harness.Marked == 0 && harness.SpacerUpdates == 0 && !b.IsLoaded, "composer response after switch does not mark or reposition other chat");

harness = New("Harness"); a = New("ChatHistoryCacheEntry");
harness.Select(pa, ca, a, 5L);
ResetYield();
first = harness.Refresh();
Task duplicate = harness.Refresh();
ReleaseYield();
await WaitUntil(() => harness._client.Calls == 1);
harness._client.Next.SetResult(null);
harness.Composer.SetResult();
await Task.WhenAll(first, duplicate);
Check(harness._client.Calls == 1 && harness.Marked == 1 && harness.Positioned == 2, "parallel loads of same selection share one operation");

harness = New("Harness"); a = New("ChatHistoryCacheEntry"); b = New("ChatHistoryCacheEntry");
harness.Select(pa, ca, a, 6L);
ResetYield();
first = harness.Refresh();
ReleaseYield();
await WaitUntil(() => harness._client.Calls == 1);
harness.Select(pb, cb, b, 7L);
harness.Select(pa, ca, a, 8L);
Task returned = harness.Refresh();
ResetYield();
var oldPage = harness._client.Next;
object client = harness._client;
client.GetType().GetField("Next")!.SetValue(client, client.GetType().GetMethod("NewGate")!.Invoke(null, null));
oldPage.SetResult(null);
await first;
await Task.Delay(25);
Check(harness._client.Calls == 1 && !a.IsLoaded, "old request cannot update A after A-B-A switch");
ReleaseYield();
await WaitUntil(() => harness._client.Calls == 2);
harness._client.Next.SetResult(null);
harness.Composer.SetResult();
await returned;
Check(harness.Marked == 1 && harness.Positioned == 2 && a.IsLoaded, "return to A starts exactly one fresh load");

harness = New("Harness"); a = New("ChatHistoryCacheEntry"); b = New("ChatHistoryCacheEntry");
harness.Select(pa, ca, a, 9L);
ResetYield();
ResetRender();
first = harness.Refresh();
ReleaseYield();
await WaitUntil(() => harness._client.Calls == 1);
harness._client.Next.SetResult(null);
await WaitUntil(() => a.View.Opacity == 0);
harness.Select(pb, cb, b, 10L);
ReleaseRender();
await first;
Check(harness.Positioned == 0 && harness.Marked == 0 && a.View.Opacity == 1 && b.View.Opacity == 1,
    "switch during layout cannot move or mark B and restores A visibility");
Console.WriteLine($"History selection: {checks} race checks passed (Windows client not built or launched).");
