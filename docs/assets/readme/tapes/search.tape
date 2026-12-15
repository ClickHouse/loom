# Re-record after scripts/prepare-sample.sh and the refunds document.
#   vhs docs/assets/readme/tapes/search.tape
Output docs/assets/readme/search.gif

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 18
Set Width 1100
Set Height 520
Set Padding 16
Set Framerate 12
Set TypingSpeed 8ms
Set Theme "Catppuccin Mocha"

Type "sh docs/assets/readme/scripts/show-search.sh"
Enter
Sleep 3s
