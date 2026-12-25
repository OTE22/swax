"""A plain GTK window for tests, with the same controls as computer_window.py."""
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gtk  # noqa: E402

window, grid, sent = Gtk.Window(title="Swax test window"), Gtk.Grid(row_spacing=6, column_spacing=6, border_width=8), [0]
name_label, name, password = Gtk.Label(label="Your name:"), Gtk.Entry(), Gtk.Entry(text="hunter2-secret", visibility=False)
name_label.set_mnemonic_widget(name)
name.get_accessible().add_relationship(__import__("gi.repository.Atk", fromlist=["Atk"]).RelationType.LABELLED_BY, name_label.get_accessible())
remember, send, delete, status = Gtk.CheckButton(label="Remember me"), Gtk.Button(label="Send"), Gtk.Button(label="Delete"), Gtk.Label(label="Nothing yet")
notes, rows, lists = Gtk.TextView(), Gtk.ListBox(), Gtk.ScrolledWindow(min_content_height=90, overlay_scrolling=False)
notes.get_buffer().set_text("line one\nline two")
for n in range(40):
    rows.add(Gtk.Label(label=f"Row {n + 1}", xalign=0))
lists.add(rows)


def on_send(_):
    sent[0] += 1
    status.set_text(f"Sent {sent[0]}")


def on_right(_, event):
    if event.button == 3:
        status.set_text("The context menu was asked for")
        return True
    return False


send.connect("clicked", on_send)
delete.connect("button-press-event", on_right)
for row, widgets in enumerate(((name_label, name), (Gtk.Label(label="Password:"), password), (remember,), (send, delete, status))):
    for column, w in enumerate(widgets):
        grid.attach(w, column, row, 1, 1)
grid.attach(notes, 0, 4, 3, 1)
grid.attach(lists, 0, 5, 3, 1)
window.add(grid)
window.connect("destroy", Gtk.main_quit)
window.connect("map-event", lambda *_: print("ready", flush=True))
window.add_events(Gdk.EventMask.KEY_PRESS_MASK)
window.set_default_size(420, 420)
window.show_all()
Gtk.main()
