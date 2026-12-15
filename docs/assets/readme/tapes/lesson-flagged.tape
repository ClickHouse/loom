# Re-record after the indexed body of fetch_page has changed and the
# link worker has marked the lesson changed (scripts/edit-sample.sh).
#   vhs docs/assets/readme/tapes/lesson-flagged.tape
Output docs/assets/readme/lesson-flagged.gif

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 18
Set Width 1100
Set Height 480
Set Padding 16
Set Framerate 12
Set TypingSpeed 8ms
Set Theme "Catppuccin Mocha"

Type "sh docs/assets/readme/scripts/show-flagged.sh"
Enter
Sleep 3s
