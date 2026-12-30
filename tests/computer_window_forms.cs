// A small Windows Forms program for tests/test_computer_dialogs.py: a click opens a dialog that the program waits for.
using System; using System.Windows.Forms;
class Shop : Form {
  Label said = new Label();
  void Ask(string what) { if (MessageBox.Show(this, what + "?", "Please confirm", MessageBoxButtons.OKCancel) == DialogResult.OK) said.Text = what + " done"; }
  Shop() {
    Text = "Swax forms window"; StartPosition = FormStartPosition.Manual; SetBounds(80, 80, 420, 260);
    var save = new Button(); save.Text = "Store"; save.SetBounds(10, 10, 90, 28); save.Click += (s, e) => Ask("Store"); Controls.Add(save);
    var sure = new CheckBox(); sure.Text = "Reminder"; sure.SetBounds(10, 45, 120, 24); Controls.Add(sure);
    var color = new ComboBox(); color.AccessibleName = "Color"; color.DropDownStyle = ComboBoxStyle.DropDownList; color.Items.AddRange(new object[] { "Red", "Green", "Blue" }); color.SelectedIndex = 0; color.SetBounds(10, 75, 150, 24); Controls.Add(color);
    said.Text = "Nothing done"; said.SetBounds(10, 110, 200, 20); Controls.Add(said);
    var bar = new MenuStrip(); var tools = new ToolStripMenuItem("Tools"); var export = new ToolStripMenuItem("Export"); export.Click += (s, e) => Ask("Export");
    bar.Dock = DockStyle.Bottom; tools.DropDownItems.Add(export); bar.Items.Add(tools); Controls.Add(bar);
  }
  [STAThread] static void Main() { Application.EnableVisualStyles(); Application.Run(new Shop()); }
}
