# Re-record against a quickstart Loom that has indexed the sample repo
# and saved the fetch_page lesson (see scripts/prepare-sample.sh).
#   vhs docs/assets/readme/tapes/lesson-linked.tape
Output docs/assets/readme/lesson-linked.gif

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 18
Set Width 1100
Set Height 520
Set Padding 16
Set Framerate 12
Set TypingSpeed 8ms
Set Theme "Catppuccin Mocha"

Type "sh docs/assets/readme/scripts/show-lesson.sh"
Enter
Sleep 3s
