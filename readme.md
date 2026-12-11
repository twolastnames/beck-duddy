


requires card snapshot from https://github.com/zetsumei8/mtga-collection-reader



## To Run
```
./bin/construct_knowledge
./bin/classify_cards
./bin/chat
```

```
./bin/construct_knowledge collection.db oracle-cards.jsonl --limit=200
./bin/classify_cards run --model=openai/gpt-oss-120b
 ./bin/classify_cards run --model=openai/gpt-oss-120b --retry-errors
./bin/chat --model=openai/gpt-oss-120b

```
