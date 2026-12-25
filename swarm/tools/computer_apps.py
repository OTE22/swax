"""Which programs the Computer button never touches, and which ones it asks about at every step.

A program is known by its file on Windows ("notepad.exe") and Linux ("gnome-text-editor"), and by its bundle id on a Mac
("com.apple.notes"). All in small letters. The names don't collide, so one list serves the three systems.
"""

import re

TERMINALS = {
    "windowsterminal.exe", "openconsole.exe", "conhost.exe", "cmd.exe", "powershell.exe", "powershell_ise.exe", "pwsh.exe", "wsl.exe",
    "wslhost.exe", "bash.exe", "mintty.exe", "git-bash.exe", "git-cmd.exe", "alacritty.exe", "wezterm-gui.exe", "kitty.exe", "putty.exe",
    "hyper.exe", "tabby.exe", "warp.exe", "conemu.exe", "conemu64.exe", "cmder.exe", "mobaxterm.exe", "termius.exe", "rio.exe",
    "securecrt.exe", "ghostty.exe",
    "com.apple.terminal", "com.googlecode.iterm2", "dev.warp.warp-stable", "org.alacritty", "net.kovidgoyal.kitty", "com.github.wez.wezterm",
    "com.mitchellh.ghostty", "co.zeit.hyper", "org.tabby", "com.termius-dmg.mac", "com.termius.mac", "com.raphaelamorim.rio",
    "com.apple.scripteditor2", "com.apple.automator",
    "gnome-terminal", "gnome-terminal-server", "ptyxis", "ptyxis-agent", "kgx", "gnome-console", "konsole", "xterm", "uxterm", "lxterm",
    "xfce4-terminal", "mate-terminal", "lxterminal", "qterminal", "terminator", "tilix", "alacritty", "kitty", "wezterm", "wezterm-gui", "foot",
    "footclient", "ghostty", "guake", "yakuake", "st", "urxvt", "rxvt", "rxvt-unicode", "cool-retro-term", "tilda", "deepin-terminal",
    "io.elementary.terminal", "cosmic-term", "warp", "warp-terminal", "hyper", "tabby", "rio", "termius-app", "putty", "blackbox", "contour",
    "org.gnome.terminal", "org.gnome.console", "org.gnome.ptyxis", "app.devsuite.ptyxis", "org.kde.konsole", "com.raggesilver.blackbox",
    "com.gexperts.tilix", "org.wezfurlong.wezterm", "io.github.kovidgoyal.kitty",
}
CODE_EDITORS = {
    "code.exe", "code - insiders.exe", "code - oss.exe", "vscodium.exe", "cursor.exe", "windsurf.exe", "trae.exe", "kiro.exe",
    "antigravity.exe", "positron.exe", "void.exe", "zed.exe", "devenv.exe", "idea64.exe", "pycharm64.exe", "webstorm64.exe",
    "phpstorm64.exe", "goland64.exe", "clion64.exe", "rider64.exe", "rubymine64.exe", "rustrover64.exe", "datagrip64.exe",
    "studio64.exe", "fleet.exe", "sublime_text.exe", "eclipse.exe", "neovide.exe", "gvim.exe",
    "com.microsoft.vscode", "com.microsoft.vscodeinsiders", "com.vscodium", "com.todesktop.230313mzl4w4u92", "com.exafunction.windsurf",
    "dev.zed.zed", "dev.zed.zed-preview", "com.apple.dt.xcode", "com.sublimetext.3", "com.sublimetext.4", "org.vim.macvim", "org.gnu.emacs",
    "com.google.android.studio", "dev.kiro.desktop", "com.google.antigravity", "com.trae.app", "co.posit.positron", "com.voideditor.code",
    "com.neovide.neovide", "com.panic.nova", "com.barebones.bbedit",
    "code", "code-insiders", "code-oss", "codium", "vscodium", "cursor", "windsurf", "trae", "kiro", "antigravity", "positron", "void", "zed",
    "zed-editor", "zeditor", "gnome-builder", "kdevelop", "kate", "geany", "emacs", "gvim", "vim.gtk3", "nvim-qt", "neovide", "sublime_text",
    "eclipse", "qtcreator", "lapce", "idea", "pycharm", "webstorm", "phpstorm", "goland", "clion", "rider", "rubymine", "rustrover",
    "datagrip", "studio", "fleet", "codeblocks", "netbeans",
    "com.visualstudio.code", "com.visualstudio.code-oss", "com.visualstudio.code.insiders", "com.vscodium.codium", "com.vscodium.codium-insiders",
    "com.sublimetext.three", "org.gnome.builder", "org.kde.kate", "org.kde.kdevelop", "org.gnu.emacs", "org.vim.vim", "io.neovim.nvim",
    "com.google.androidstudio", "org.eclipse.java", "io.qt.qtcreator", "org.geany.geany",
}
PASSWORD_APPS = {
    "1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe", "lastpass.exe", "dashlane.exe", "nordpass.exe", "enpass.exe",
    "protonpass.exe", "proton pass.exe", "roboform.exe", "keeper.exe", "keeperpasswordmanager.exe", "authy.exe", "ente auth.exe",
    "com.apple.passwords", "com.apple.keychainaccess", "com.1password.1password", "com.agilebits.onepassword7", "com.bitwarden.desktop",
    "org.keepassxc.keepassxc", "com.lastpass.lastpassmacdesktop", "com.dashlane.dashlanephonefinal", "in.sinew.enpass-desktop.app",
    "me.proton.pass.electron", "com.nordsec.nordpass", "com.keepersecurity.passwordmanager", "com.markmcguill.strongbox.mac", "io.ente.auth.mac",
    "keepassxc", "keepass2", "keepass", "bitwarden", "bitwarden-app", "1password", "seahorse", "gnome-keyring-daemon", "gnome-keyring-3",
    "kwalletmanager", "kwalletmanager5", "kwalletd5", "kwalletd6", "secrets", "org.gnome.world.secrets", "lastpass", "enpass", "proton-pass",
    "nordpass", "keeperpasswordmanager", "authenticator", "ente_auth",
    "org.gnome.seahorse.application", "com.onepassword.onepassword", "org.gnome.authenticator", "com.belmoussaoui.authenticator", "io.ente.auth",
}
SECURITY = {
    "consent.exe", "credentialuibroker.exe", "logonui.exe", "lsass.exe", "sechealthui.exe", "securityhealthhost.exe",
    "securityhealthsystray.exe", "smartscreen.exe", "useraccountcontrolsettings.exe", "regedit.exe", "mmc.exe", "taskmgr.exe",
    "procexp.exe", "procexp64.exe", "processhacker.exe", "systeminformer.exe", "certmgr.exe", "msconfig.exe",
    "com.apple.securityagent", "com.apple.loginwindow", "com.apple.activitymonitor", "com.apple.diskutility", "com.apple.console",
    "com.apple.localauthentication.uiagent", "com.apple.localauthenticationremoteservice", "com.apple.coreservices.uiagent",
    "com.apple.usernotificationcenter", "com.apple.directoryutility", "com.apple.migrateassistant", "com.apple.accessibility.universalaccessauthwarn",
    "com.apple.systemprofiler", "com.apple.installer",
    "gnome-shell", "polkit-gnome-authentication-agent-1", "polkit-mate-authentication-agent-1", "polkit-kde-authentication-agent-1",
    "lxqt-policykit-agent", "lxpolkit", "xfce-polkit", "gcr-prompter", "gcr4-ssh-askpass", "ssh-askpass", "gnome-ssh-askpass", "ksshaskpass",
    "pinentry", "pinentry-gtk-2", "pinentry-gtk", "pinentry-gnome3", "pinentry-qt", "pinentry-qt5", "pinentry-x11", "gnome-system-monitor",
    "plasma-systemmonitor", "ksysguard", "mate-system-monitor", "xfce4-taskmanager", "gparted", "gpartedbin", "gufw", "firewall-config",
    "gnome-disks", "dconf-editor", "gdm-session-worker", "sddm", "sddm-greeter", "lightdm-gtk-greeter", "light-locker", "xscreensaver",
}
REMOTE = {
    "mstsc.exe", "msrdc.exe", "windows365.exe", "teamviewer.exe", "anydesk.exe", "rustdesk.exe", "vmconnect.exe", "virtualboxvm.exe",
    "vmware.exe", "vmplayer.exe", "vncviewer.exe", "parsecd.exe",
    "com.microsoft.rdc.macos", "com.teamviewer.teamviewer", "com.philandro.anydesk", "com.apple.screensharing", "com.carriez.rustdesk",
    "com.vmware.fusion", "com.utmapp.utm", "com.parallels.desktop.console", "com.parallels.vm", "org.virtualbox.app.virtualboxvm",
    "com.realvnc.vncviewer", "tv.parsec.www",
    "remmina", "vinagre", "gnome-connections", "krdc", "xfreerdp", "xfreerdp3", "wlfreerdp", "rdesktop", "vncviewer", "xtigervncviewer",
    "virt-manager", "virt-viewer", "remote-viewer", "gnome-boxes", "virtualboxvm", "vmware", "vmplayer", "vmware-vmx", "qemu-system-x86_64",
    "teamviewer", "anydesk", "rustdesk", "parsecd", "moonlight",
    "org.remmina.remmina", "org.gnome.connections", "org.gnome.boxes", "com.anydesk.anydesk", "org.virt_manager.virt-manager", "org.kde.krdc",
    "org.virt_manager.virt_manager", "com.moonlight_stream.moonlight",
}
OURS = {                                            # swax's own question windows are among these
    "swax.exe", "python.exe", "pythonw.exe", "node.exe", "org.python.python", "com.github.electron", "swax", "python", "python3", "pypy3", "node",
    "electron", "java", "gjs", "gjs-console", "perl", "ruby", "bash", "sh", "wine-preloader", "wine64-preloader",
}
# in these a harmless looking step can start any program or change the computer, so every step is asked for
EVERY_STEP = {
    "explorer.exe", "systemsettings.exe", "searchhost.exe", "startmenuexperiencehost.exe", "searchapp.exe", "control.exe",
    "com.apple.finder", "com.apple.systempreferences", "com.apple.systemsettings", "com.apple.dock", "com.apple.spotlight", "com.apple.shortcuts",
    "com.apple.controlcenter", "com.apple.systemuiserver", "com.runningwithcrayons.alfred", "com.raycast.macos",
    "nautilus", "dolphin", "thunar", "nemo", "nemo-desktop", "caja", "caja-desktop", "pcmanfm", "pcmanfm-qt", "gnome-control-center",
    "systemsettings", "systemsettings5", "cinnamon-settings", "mate-control-center", "xfce4-settings-manager", "xfce4-appfinder", "xfdesktop",
    "xfce4-panel", "plasmashell", "krunner", "cinnamon", "mate-panel", "gnome-software", "plasma-discover", "gnome-tweaks", "rofi", "ulauncher",
    "albert", "xdg-desktop-portal-gnome", "xdg-desktop-portal-gtk", "xdg-desktop-portal-kde", "software-properties-gtk",
}
# Enter is a new line in these, and sends nothing
WRITING_APPS = {
    "notepad.exe", "notepad++.exe", "winword.exe", "wordpad.exe", "excel.exe", "powerpnt.exe", "onenote.exe", "soffice.bin",
    "soffice.exe", "obsidian.exe", "typora.exe", "mspaint.exe", "calculatorapp.exe", "calc.exe",
    "com.apple.textedit", "com.apple.notes", "com.apple.iwork.pages", "com.apple.iwork.numbers", "com.apple.iwork.keynote", "com.apple.stickies",
    "com.apple.calculator", "com.microsoft.word", "com.microsoft.excel", "com.microsoft.powerpoint", "com.microsoft.onenote.mac", "md.obsidian",
    "abnerworks.typora", "org.libreoffice.script",
    "gnome-text-editor", "gedit", "mousepad", "xed", "pluma", "kwrite", "featherpad", "leafpad", "l3afpad", "abiword", "gnumeric", "obsidian",
    "typora", "gnome-calculator", "kcalc", "galculator", "marker", "apostrophe",
}
FAMILIES = {"com.jetbrains.": CODE_EDITORS}         # one bundle id for each of their programs

OFF_LIMITS = [(TERMINALS, "a terminal: use the bash or powershell tool instead"), (CODE_EDITORS, "a code editor, where swax asks its own questions"),
              (PASSWORD_APPS, "a password app"), (SECURITY, "one of the system's own security or repair tools"),
              (REMOTE, "another computer's screen"), (OURS, "part of swax, or a program without a name of its own")]
OFF_LIMITS_NAMES = re.compile(r"(?i)\b(terminal|powershell|command prompt|cmd|bash|wsl|ubuntu|debian|\w*term|konsole|console|visual studio|vs ?code|"
                              r"registry editor|windows security|passwords?|keychain\w*|keyring|k?wallet manager|bitwarden|1password|keepass\w*|"
                              r"task manager|system monitor|activity monitor|disk utility|remote desktop|script editor|automator)\b")
