# 5. English terms stand at the end of a line in Persian texts

A phone lays out a line that mixes Persian and English by direction runs, so a repo name, a task id or a number
inside a Persian sentence moves to the wrong place and the sentence reads out of order. We decide that a Persian
text keeps each sentence fully Persian and puts every English term (repo, task id, link, a number with an English
unit) at the end of its line, or on a line of its own. A test fails when a Persian line holds an English term
anywhere else. English texts are unchanged. The cost is that some sentences get longer or split in two, and the
language files must be written with this rule in mind.
