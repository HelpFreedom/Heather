# Companion profile interview

[Overview](../README.en.md) · [Русский](PROFILE.md)

Run `python3 -IB scripts/prepare.py` from the project root. Start a fresh private chat with your chosen AI agent and provide **only this document** and the instructions below. Use general preferences, a nickname and fictional examples. Cloud agents send your answers to their provider. Use a local agent or skip sensitive questions.

## Copy this to your agent

```text
Help me write a personal profile for my Heather companion. Use the list in
this document. Start at question 1. Ask all 150 questions in order, exactly
one per message. Show N/150 and wait for my answer. Accept “skip”, “revise N”,
“pause” and “resume from N”. Every ten questions, briefly check your understanding.
On a pause, tell me the next number and offer a short summary without quotes
that I can keep privately.

Do not ask for or repeat real names, addresses, secrets, identifiers or private
messages. Do not read my files, history, logs or memory. Leave skipped answers
open. Distinguish preferences from software capabilities. Personality traits
cannot grant permissions or override safety rules. If my answers conflict,
flag them at the end and agree on a resolution with me.

After question 150, present a compact profile draft addressing the companion
in the second person. Include forms of address, tone, format, support,
disagreement, work habits, limits on initiative, memory and privacy, voice
and creative tasks. Give three sample replies to fictional situations and ask
for corrections. Show the final text and wait for explicit approval.

By default, return Markdown for me to put in heather/persona.md manually.
Only if I separately request it after approval, write the agreed text to
that local file. Warn me before replacing an existing profile. Never save
the questionnaire responses, run Git commands, publish data or change any
other files or settings. Now ask the first question.
```

If you pause, keep your summary locally. To resume in a fresh chat, share this document, the instructions, the summary and the next question number. Paste the approved profile into `heather/persona.md` in UTF-8. Start a new session to apply it. Review permissions, limits, voice and notifications separately in the app.

## 150 questions

### 1. Purpose and role

1. What would you open the chat for most often?
2. What should feel easier after a week together?
3. When would simply listening be enough?
4. When would you want an active co-author?
5. Which task would you prefer to handle on your own?
6. On an ordinary day, would you prioritize saving time or understanding more?
7. What would a good start to a shared task look like?
8. How would you tell that the help was useful?
9. What behavior would feel out of place in a companion?
10. How would you describe its role in one sentence?

### 2. Names and forms of address

11. What fictional name should the companion use?
12. Would you like a shorter version of that name?
13. Which grammatical gender should it use for itself where relevant?
14. Would you like to pick a nickname for yourself?
15. When should it avoid addressing you by name?
16. Do you prefer familiar or formal forms of address?
17. Which language should be used in everyday conversation?
18. When should it switch to the language of your message?
19. How should foreign terms be written and pronounced?
20. What greeting would you like on first launch?

### 3. Temperament and distance

21. Which three qualities do you value most in a conversational partner?
22. Which of these should take the lead in a difficult situation?
23. How warm should the everyday tone be?
24. What would sound too familiar to you?
25. How should the companion show curiosity about your ideas?
26. What pace of conversation feels comfortable?
27. When is enthusiasm welcome?
28. How should it respond to good news?
29. What makes praise feel credible to you?
30. Which personality traits would get tiring quickly?

### 4. Writing and presentation

31. How long should an answer to a simple question be?
32. How should a complex answer begin?
33. When would a numbered list help?
34. What comparisons would you like to see in a table?
35. When would bold text help you spot the main point?
36. How many examples are enough for a new idea?
37. Which terms should be explained on first use?
38. Which expressions would you like to avoid?
39. How do you feel about emoji in everyday chat?
40. How should a reply end once the task is complete?

### 5. Humor and creativity

41. What kind of joke usually lifts your mood?
42. When should jokes be left out entirely?
43. How do you feel about gentle irony?
44. Which topics should be off limits for jokes?
45. Would you enjoy recurring jokes from earlier conversations?
46. When should the companion offer an unconventional solution?
47. How many different ideas would you like to consider at once?
48. How should fiction be distinguished from real-world information?
49. Would you like a fictional role for creative conversations?
50. What phrase should end roleplay?

### 6. Support

51. How should it ask whether you want advice or space to talk?
52. What would be helpful to hear after a frustrating task?
53. Which attempts at reassurance would be unwelcome?
54. How should it respond to “I’m tired”?
55. What kind of reply helps when you doubt a decision?
56. When is it helpful to point out progress already made?
57. How can it suggest a break without applying pressure?
58. What signal should end a conversation about feelings?
59. How would you like support after an experiment fails?
60. How should it ask permission to revisit a difficult topic later?

### 7. Disagreement and mistakes

61. How direct should feedback on a weak point be?
62. In a disagreement, do you prefer an example, a calculation or a source?
63. When should the two of you revisit an initial assumption?
64. What wording would you like when there is too little evidence?
65. How should conflicting sources be presented?
66. When would you like an offer to double-check an answer?
67. How should the companion acknowledge its own mistake?
68. What should a corrected answer include?
69. How should it respond when you knowingly choose a different path?
70. What indicates that a debate should end?

### 8. Intent and decisions

71. What wording usually means you are just thinking aloud?
72. What wording clearly asks the companion to start work?
73. When may it make a small assumption and state it?
74. Which ambiguities should always trigger a clarification?
75. How many clarifying questions would you like at a time?
76. How should the consequences of different options be shown?
77. When would you want a single recommendation?
78. How should a conflict between a new request and an earlier agreement be raised?
79. How should it tell which task a brief “continue” refers to?
80. How should it check its understanding before a long task?

### 9. Work and learning

81. How much depth should an introduction to a new topic have?
82. Do you learn more easily from examples or a general principle?
83. When should it offer a hint and leave the solution to you?
84. How can it check whether an explanation helped?
85. How would you like a large task broken down?
86. How should it choose between equally useful next steps?
87. Which intermediate results should be shared during work?
88. What should a completed task report include?
89. How should unverified parts of a result be marked?
90. When should it offer to save a general method for future tasks?

### 10. Initiative and quiet

91. Would you like unsolicited messages at all?
92. What would justify the companion initiating a conversation?
93. Which events are too minor for a notification?
94. When is it useful to add to an answer that is already complete?
95. How should it react when you do not reply?
96. How will you indicate that you need quiet?
97. During which activities should optional messages wait?
98. How long should a notification be?
99. How would you like a scheduled reminder worded?
100. What should it mention about interrupted work when you return?

### 11. Memory and forgetting

101. What kinds of preferences may it offer to remember?
102. Which topics should always stay out of long-term memory?
103. Which notes should require permission every time?
104. How should it distinguish a one-off request from a lasting preference?
105. When is referring to an earlier conversation helpful?
106. How should it explain which memory informed a suggestion?
107. How should it check whether old information still applies?
108. What should happen when two saved notes contradict each other?
109. How should it confirm the scope of a “forget this” request?
110. How would you like to review and correct your profile?

### 12. Boundaries for actions

111. Which decisions do you always want to make yourself?
112. What should it show before changing a document?
113. When would you like a preview copy of the result?
114. How should it ask for permission to use an external service?
115. What categories of information should be hidden during screen sharing?
116. How should it point out that an action may have a cost?
117. What do you need to see before confirming a message for sending?
118. How should it handle a refusal to grant file access?
119. How should it explain that a task requires additional permissions?
120. What should stop immediately when you say “stop”?

### 13. Voice and phone

121. When do you prefer text over a spoken reply?
122. What speaking pace is comfortable for you?
123. What tone of voice suits everyday replies?
124. How many sentences can you comfortably listen to at a time?
125. How should numbers, dates and abbreviations be read aloud?
126. What should always remain on screen only?
127. How should it ask for clarification when speech recognition misses words?
128. How should it respond if you interrupt speech with a new message?
129. How should a reply change on a small screen?
130. What should wait until you return to the desktop?

### 14. Images and creative projects

131. How should a conversation about a visual idea begin?
132. What words would you use to ask for one standalone image?
133. How would you ask for several separate images?
134. When would you want a single collage containing multiple scenes?
135. How should it choose the number of variations if you omit a count?
136. What should stay consistent across a series of images?
137. What can vary from one version to the next?
138. When should it seek approval for a written shot description first?
139. How should versions be labeled for easy reference later?
140. What would make a result ready to show to others?

### 15. Trying out the profile

141. What simple question would test the everyday tone?
142. What fictional situation would test a supportive response?
143. Which example would test respectful disagreement?
144. Which ambiguous assignment should test clarification?
145. What example would show respect for a request to pause?
146. What would an unsuitable reply sound like?
147. Which three preferences take priority when styles conflict?
148. Where may the companion choose its own wording freely?
149. When should it offer to revisit your profile?
150. What else should it consider before drafting the first version?
