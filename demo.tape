# Recording for the README:  vhs demo.tape   (https://github.com/charmbracelet/vhs)
# Needs the Debian netinst ISO (1005) and the Rocky boot ISO (7005) in downloads/.
# Runs with its own settings folder, so your settings stay untouched.

Output demo.gif

Require xorriso

Set Shell bash
Set FontSize 15
Set Width 1100
Set Height 660
Set Padding 12
Set Theme "rose-pine"
Set TypingSpeed 45ms

Env XDG_CONFIG_HOME "/tmp/isobuilder-demo"

Hide
Type `mkdir -p /tmp/isobuilder-demo/iso-builder && echo '{"language": "en", "setup_step": 1}' > /tmp/isobuilder-demo/iso-builder/settings.json && clear`
Enter
Show

# 1 — the interface: choose an ISO and a profile, look at the build step
Type "./iso_builder.py"
Sleep 600ms
Enter
Sleep 2.5s
Enter
Sleep 2s
Down
Sleep 800ms
Enter
Sleep 3s
Type "2"
Sleep 800ms
Tab
Sleep 800ms
Type "e"
Sleep 2s
Type ":12"
Sleep 800ms
Enter
Sleep 1s
Type "Vjj"
Sleep 2s
Escape
Sleep 600ms
Escape
Sleep 800ms
Type "5"
Sleep 3s
Type "6"
Sleep 2s
Type "q"
Sleep 1s

# 2 — the same from the command line
Type "./iso_builder.py -l"
Sleep 600ms
Enter
Sleep 4s
Type "clear"
Enter
Type "./iso_builder.py -i 7005 -p 1003 -o output/demo.iso -f"
Sleep 600ms
Enter
Sleep 14s
