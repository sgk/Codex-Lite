using System.Reflection;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

var root = args.Single();
var source = File.ReadAllText(Path.Combine(root, "windows/CodexLite/MainWindow.xaml.cs"));
var tree = CSharpSyntaxTree.ParseText(source);
var names = new HashSet<string> { "HistoryContentChanged", "ScheduleHistoryScrollUpdate", "MessagesList_ScrollChanged" };
var methods = tree.GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>()
    .Where(method => names.Contains(method.Identifier.Text)).Select(method => method.ToFullString()).ToArray();
if (methods.Length != names.Count) throw new Exception("Missing actual scroll methods");
var stub = """
using System;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
public class FakeTab { public bool IsSelected = true; }
public class ChatHistoryCacheEntry {
  public ListBox View = new();
  public bool IsLoaded = true, SuppressScrollUpdates, PendingScrollUpdate, ScrollUpdateScheduled, WasNearEnd = true;
  public double VerticalOffset, PendingVerticalOffset;
}
public class Harness : Window {
  public ListBox ActiveMessagesList = new();
  public bool _isMessageScrollBarPointerDown;
  public long _messageScrollInteractionVersion;
  public double _savedMessageVerticalOffset;
  public FakeTab ConversationTab = new();
  public System.Collections.Generic.Dictionary<ListBox, ChatHistoryCacheEntry> Entries = new();
  private ChatHistoryCacheEntry? CurrentChatHistoryCache() => Entries.TryGetValue(ActiveMessagesList, out var entry) ? entry : null;
  public void Register(ChatHistoryCacheEntry entry) {
    Entries.Add(entry.View, entry);
    entry.View.AddHandler(ScrollViewer.ScrollChangedEvent, new ScrollChangedEventHandler(MessagesList_ScrollChanged));
  }
  private static T? FindVisualChild<T>(DependencyObject root, Func<T, bool> predicate) where T : DependencyObject {
    for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++) {
      var child = VisualTreeHelper.GetChild(root, i);
      if (child is T found && predicate(found)) return found;
      var nested = FindVisualChild<T>(child, predicate);
      if (nested is not null) return nested;
    }
    return null;
  }
  public ScrollViewer Viewer(ChatHistoryCacheEntry entry) => FindVisualChild<ScrollViewer>(entry.View, _ => true)!;
  public void Change(ChatHistoryCacheEntry entry) => HistoryContentChanged(entry);
  public void Schedule(ChatHistoryCacheEntry entry) => ScheduleHistoryScrollUpdate(entry);
""" + string.Join("\n", methods) + "\n}";
var refs = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!).Split(Path.PathSeparator)
    .Append(typeof(Window).Assembly.Location).Append(typeof(Visual).Assembly.Location)
    .Distinct(StringComparer.OrdinalIgnoreCase).Select(path => MetadataReference.CreateFromFile(path));
var compilation = CSharpCompilation.Create("WpfHistoryScrollHarness", [CSharpSyntaxTree.ParseText(stub)], refs,
    new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));
using var dll = new MemoryStream();
var result = compilation.Emit(dll);
if (!result.Success) throw new Exception(string.Join("\n", result.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error)));
var assembly = Assembly.Load(dll.ToArray());
Exception? error = null;
var thread = new Thread(() =>
{
    dynamic harness = Activator.CreateInstance(assembly.GetType("Harness")!)!;
    dynamic first = Activator.CreateInstance(assembly.GetType("ChatHistoryCacheEntry")!)!;
    dynamic second = Activator.CreateInstance(assembly.GetType("ChatHistoryCacheEntry")!)!;
    try
    {
        var firstList = (ListBox)first.View;
        var secondList = (ListBox)second.View;
        harness.Register(first);
        harness.Register(second);
        var grid = new Grid();
        foreach (var list in new[] { firstList, secondList })
        {
            ScrollViewer.SetCanContentScroll(list, true);
            VirtualizingPanel.SetIsVirtualizing(list, true);
            VirtualizingPanel.SetScrollUnit(list, ScrollUnit.Pixel);
            for (var i = 0; i < 150; i++) list.Items.Add($"message {i}");
            grid.Children.Add(list);
        }
        secondList.Visibility = Visibility.Hidden;
        harness.ActiveMessagesList = firstList;
        harness.Content = grid;
        harness.Width = 320d;
        harness.Height = 220d;
        harness.ShowInTaskbar = false;
        harness.ShowActivated = false;
        harness.Opacity = 0d;
        harness.Show();
        void Pump()
        {
            ((Window)harness).UpdateLayout();
            var frame = new DispatcherFrame();
            Dispatcher.CurrentDispatcher.BeginInvoke(DispatcherPriority.ApplicationIdle, new Action(() => frame.Continue = false));
            Dispatcher.PushFrame(frame);
            ((Window)harness).UpdateLayout();
        }
        Pump();
        var viewer = (ScrollViewer)harness.Viewer(first);
        viewer.ScrollToEnd();
        Pump();
        first.VerticalOffset = viewer.VerticalOffset;
        var wasEnd = viewer.ScrollableHeight;
        firstList.Items.Add("new visible message");
        harness.Change(first);
        Pump();
        if (viewer.ScrollableHeight <= wasEnd || Math.Abs(viewer.ScrollableHeight - viewer.VerticalOffset) > 2)
            throw new Exception("visible chat did not follow the new end");
        firstList.Items.Add("late layout change");
        Pump();
        if (Math.Abs(viewer.ScrollableHeight - viewer.VerticalOffset) > 2)
            throw new Exception("late layout height change did not follow the end");
        viewer.ScrollToVerticalOffset(350);
        Pump();
        var anchor = viewer.VerticalOffset;
        first.VerticalOffset = anchor;
        first.WasNearEnd = false;
        firstList.Items.Add("new message while reading earlier history");
        harness.Change(first);
        Pump();
        if (Math.Abs(viewer.VerticalOffset - anchor) > 2) throw new Exception("visible past-history position moved");
        firstList.Visibility = Visibility.Hidden;
        secondList.Visibility = Visibility.Visible;
        harness.ActiveMessagesList = secondList;
        Pump();
        firstList.Items.Add("new hidden message");
        harness.Change(first);
        if (!first.PendingScrollUpdate) throw new Exception("hidden change was not deferred");
        secondList.Visibility = Visibility.Hidden;
        firstList.Visibility = Visibility.Visible;
        harness.ActiveMessagesList = firstList;
        harness.Schedule(first);
        Pump();
        if (Math.Abs(viewer.VerticalOffset - anchor) > 2) throw new Exception("hidden past-history position moved");
        viewer.ScrollToEnd();
        Pump();
        first.VerticalOffset = viewer.VerticalOffset;
        first.WasNearEnd = true;
        firstList.Visibility = Visibility.Hidden;
        secondList.Visibility = Visibility.Visible;
        harness.ActiveMessagesList = secondList;
        firstList.Items.Add("another hidden message");
        harness.Change(first);
        secondList.Visibility = Visibility.Hidden;
        firstList.Visibility = Visibility.Visible;
        harness.ActiveMessagesList = firstList;
        harness.Schedule(first);
        Pump();
        if (Math.Abs(viewer.ScrollableHeight - viewer.VerticalOffset) > 2) throw new Exception("hidden chat did not follow");
        Console.WriteLine("WPF history scrolling: visible and hidden follow, late layout, visible and hidden position preservation passed (Windows client not built or launched).");
    }
    catch (Exception ex) { error = ex; }
    finally { ((Window)harness).Close(); Dispatcher.CurrentDispatcher.InvokeShutdown(); }
});
thread.SetApartmentState(ApartmentState.STA);
thread.Start();
thread.Join();
if (error is not null) throw error;
