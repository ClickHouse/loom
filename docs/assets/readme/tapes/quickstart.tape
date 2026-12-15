# Re-record against a quickstart Loom (auth off, localhost:7777).
#   vhs docs/assets/readme/tapes/quickstart.tape
Output docs/assets/readme/quickstart.gif

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 18
Set Width 1100
Set Height 640
Set Padding 16
Set Framerate 12
Set TypingSpeed 8ms
Set Theme "Catppuccin Mocha"

Type "sh docs/assets/readme/scripts/show-quickstart.sh"
Enter
Sleep 4s
