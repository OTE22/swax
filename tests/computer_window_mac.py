"""A plain Mac window for tests, with the same controls as computer_window.py."""
import AppKit
import objc
from Foundation import NSMakeRect, NSObject

app = AppKit.NSApplication.sharedApplication()
app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(NSMakeRect(200, 200, 420, 300), 15, AppKit.NSBackingStoreBuffered, False)
window.setTitle_("Swax test window")
status = AppKit.NSTextField.labelWithString_("Nothing yet")
sent = [0]


class Target(NSObject):
    @objc.IBAction
    def send_(self, sender):
        sent[0] += 1
        status.setStringValue_(f"Sent {sent[0]}")


target = Target.alloc().init()
name, secret = AppKit.NSTextField.alloc().init(), AppKit.NSSecureTextField.alloc().init()
name.setAccessibilityTitle_("Your name")
name.setAccessibilityLabel_("Your name")
secret.setStringValue_("hunter2-secret")
send = AppKit.NSButton.buttonWithTitle_target_action_("Send", target, b"send:")
delete = AppKit.NSButton.buttonWithTitle_target_action_("Delete", None, None)
remember = AppKit.NSButton.checkboxWithTitle_target_action_("Remember me", None, None)
notes = AppKit.NSTextView.alloc().init()
notes.setString_("line one\nline two")
for view, box in ((name, (110, 260, 280, 24)), (secret, (110, 230, 280, 24)), (remember, (10, 200, 200, 24)), (send, (10, 165, 90, 30)), (delete, (110, 165, 90, 30)),
                  (status, (220, 170, 150, 20)), (notes, (10, 20, 390, 130))):
    view.setFrame_(NSMakeRect(*box))
    window.contentView().addSubview_(view)
menu, edit = AppKit.NSMenu.alloc().init(), AppKit.NSMenu.alloc().initWithTitle_("Edit")          # as every app has: cmd+a goes through it
edit.addItemWithTitle_action_keyEquivalent_("Select All", b"selectAll:", "a")
for title, inside in (("App", AppKit.NSMenu.alloc().initWithTitle_("App")), ("Edit", edit)):
    menu.addItemWithTitle_action_keyEquivalent_(title, None, "").setSubmenu_(inside)
app.setMainMenu_(menu)
window.makeKeyAndOrderFront_(None)
app.activateIgnoringOtherApps_(True)
print("ready", flush=True)
app.run()
