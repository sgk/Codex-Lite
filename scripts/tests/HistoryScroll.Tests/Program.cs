using System.Reflection;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

var root = args.Single();
var text = File.ReadAllText(Path.Combine(root, "windows/CodexLite/MainWindow.xaml.cs"));
var tree = CSharpSyntaxTree.ParseText(text);
var syntaxErrors = tree.GetDiagnostics().Where(d => d.Severity == DiagnosticSeverity.Error).ToArray();
if (syntaxErrors.Length > 0) throw new Exception(string.Join("\n", syntaxErrors.Select(e => e.ToString())));
var names = new HashSet<string> { "HistoryContentChanged", "ScheduleHistoryScrollUpdate" };
var methods = tree.GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>()
    .Where(method => names.Contains(method.Identifier.Text)).Select(method => method.ToFullString()).ToArray();
if (methods.Length != names.Count) throw new Exception("Missing actual scroll methods");
var stub = """
using System;
using System.Collections.Generic;
public enum DispatcherPriority { Background }
public class FakeDispatcher {
  public Queue<Action> Pending = new();
  public void BeginInvoke(Action action, DispatcherPriority priority) => Pending.Enqueue(action);
  public void Flush() { while (Pending.Count > 0) Pending.Dequeue()(); }
}
public class ScrollViewer {
  public double VerticalOffset;
  public double End = 1000;
  public void ScrollToEnd() => VerticalOffset = End;
  public void ScrollToVerticalOffset(double value) => VerticalOffset = value;
}
public class FakeTab { public bool IsSelected = true; }
public class ChatHistoryCacheEntry {
  public object View = new();
  public bool IsLoaded = true;
  public bool SuppressScrollUpdates;
  public bool PendingScrollUpdate;
  public bool ScrollUpdateScheduled;
  public bool WasNearEnd = true;
  public double VerticalOffset;
  public double PendingVerticalOffset;
}
public class Harness {
  public object ActiveMessagesList = new();
  public bool _isMessageScrollBarPointerDown;
  public long _messageScrollInteractionVersion;
  public FakeDispatcher Dispatcher = new();
  public FakeTab ConversationTab = new();
  public Dictionary<object, ScrollViewer> Viewers = new();
  private T? FindVisualChild<T>(object view, Func<T, bool> predicate) where T : class => Viewers[view] as T;
  public void Change(ChatHistoryCacheEntry entry) => HistoryContentChanged(entry);
  public void Schedule(ChatHistoryCacheEntry entry) => ScheduleHistoryScrollUpdate(entry);
""" + string.Join("\n", methods) + "\n}";
var refs = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!).Split(Path.PathSeparator)
    .Select(path => MetadataReference.CreateFromFile(path));
var compilation = CSharpCompilation.Create("HistoryScrollHarness", [CSharpSyntaxTree.ParseText(stub)], refs,
    new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));
using var dll = new MemoryStream();
var result = compilation.Emit(dll);
if (!result.Success) throw new Exception(string.Join("\n", result.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error)));
var assembly = Assembly.Load(dll.ToArray());
dynamic harness = Activator.CreateInstance(assembly.GetType("Harness")!)!;
dynamic first = Activator.CreateInstance(assembly.GetType("ChatHistoryCacheEntry")!)!;
dynamic second = Activator.CreateInstance(assembly.GetType("ChatHistoryCacheEntry")!)!;
dynamic firstViewer = Activator.CreateInstance(assembly.GetType("ScrollViewer")!)!;
dynamic secondViewer = Activator.CreateInstance(assembly.GetType("ScrollViewer")!)!;
harness.Viewers.Add(first.View, firstViewer);
harness.Viewers.Add(second.View, secondViewer);
var checks = 0;
void Check(bool condition, string label) { if (!condition) throw new Exception(label); checks++; }
harness.ActiveMessagesList = first.View;
firstViewer.VerticalOffset = 900;
harness.Change(first);
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 1000, "visible chat at end follows new content");
harness.ActiveMessagesList = second.View;
firstViewer.VerticalOffset = 600;
first.VerticalOffset = 600;
harness.Change(first);
Check(first.PendingScrollUpdate && firstViewer.VerticalOffset == 600, "hidden chat defers follow");
harness.ActiveMessagesList = first.View;
harness.Schedule(first);
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 1000 && !first.PendingScrollUpdate, "hidden end-follow resumes when selected");
first.WasNearEnd = false;
first.VerticalOffset = 350;
firstViewer.VerticalOffset = 350;
harness.ActiveMessagesList = second.View;
harness.Change(first);
firstViewer.VerticalOffset = 450; // Virtualized layout shifted while hidden.
harness.ActiveMessagesList = first.View;
harness.Schedule(first);
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 350, "hidden past-history position is restored");
first.WasNearEnd = true;
firstViewer.VerticalOffset = 500;
harness.Change(first);
harness._messageScrollInteractionVersion++;
first.WasNearEnd = false;
firstViewer.VerticalOffset = 250;
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 250, "new user input cancels a pending automatic scroll");
first.WasNearEnd = true;
firstViewer.VerticalOffset = 950;
harness.Change(first);
harness._messageScrollInteractionVersion++;
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 1000, "interaction still near the end keeps following");
firstViewer.VerticalOffset = 250;
first.WasNearEnd = true;
harness._isMessageScrollBarPointerDown = true;
harness.Change(first);
harness.Dispatcher.Flush();
Check(first.PendingScrollUpdate && firstViewer.VerticalOffset == 250, "scrollbar drag is never interrupted");
harness._isMessageScrollBarPointerDown = false;
first.WasNearEnd = false;
first.PendingVerticalOffset = 125;
harness.Schedule(first);
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 125, "deferred update uses final user position after drag");
first.WasNearEnd = false;
first.VerticalOffset = 225;
firstViewer.VerticalOffset = 225;
harness.Change(first);
harness.Change(first);
Check(harness.Dispatcher.Pending.Count == 1, "streaming updates are coalesced");
firstViewer.VerticalOffset = 300;
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 225, "visible past-history position is preserved");
first.WasNearEnd = true;
harness.Change(first);
harness.ActiveMessagesList = second.View;
harness.Dispatcher.Flush();
Check(first.PendingScrollUpdate, "switching chats during scheduled update retains pending follow");
harness.ActiveMessagesList = first.View;
harness.Schedule(first);
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 1000, "pending follow applies after switching back");
first.SuppressScrollUpdates = true;
harness.Change(first);
Check(!first.PendingScrollUpdate && harness.Dispatcher.Pending.Count == 0, "older-history insertion owns its scroll adjustment");
first.SuppressScrollUpdates = false;
first.WasNearEnd = true;
harness.ConversationTab.IsSelected = false;
firstViewer.VerticalOffset = 400;
harness.Change(first);
Check(first.PendingScrollUpdate && harness.Dispatcher.Pending.Count == 0, "hidden conversation tab defers follow");
harness.ConversationTab.IsSelected = true;
harness.Schedule(first);
harness.Dispatcher.Flush();
Check(firstViewer.VerticalOffset == 1000, "returning to conversation tab applies deferred follow");
Console.WriteLine($"History scrolling: {checks} checks passed (Windows client not built or launched).");
