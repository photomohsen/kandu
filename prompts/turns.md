## Turns
Each tool call is a turn, and each turn reads the whole run so far again: a run costs about its turns times its length.
- Send independent reads and searches together, in one turn. Read only the part of a file you need, and never read the same thing twice.
- Run a long command, such as the test command, in the foreground with a timeout that fits it, and read its result once. Only a command longer than the longest timeout goes to the background; then wait for it with one `Monitor` call, never with `sleep` or a loop of checks.
- Stop as soon as your finish condition is met.
