# Re-record against a quickstart install. Playback is sped so the wait
# fits one short capture; the script itself waits until health answers.
#   vhs docs/assets/readme/tapes/spin-up.tape
Output docs/assets/readme/spin-up.gif

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 18
Set Width 1100
Set Height 280
Set Padding 16
Set Framerate 10
Set PlaybackSpeed 2.5
Set TypingSpeed 8ms
Set Theme "Catppuccin Mocha"

Type "sh docs/assets/readme/scripts/show-restart.sh"
Enter
Sleep 32s
