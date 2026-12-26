# How the numbers were measured

`localise.py` takes real bugs from [SWE-bench Verified](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified). Each one is a container with a well-known project as it was before a bug was fixed, a test that fails because of the bug, and the fix that the maintainers made.

For each bug it runs the failing test alone, then with the recorder, and follows the trail back from the failure. Then it checks whether the trail passes through a function that the real fix changed, and whether it passes through a changed line. No AI takes part, so the result is the same every time.

- **Practice bugs** ([practice.txt](practice.txt), 33): used while I improved the trail. [Result](../results/practice.json): 17 of 30 with 50 steps, 6 of 30 with the error message alone.
- **Unseen bugs** ([unseen.txt](unseen.txt), 100, drawn at random from 329 others whose projects should have Python 3.8 or newer): used for the numbers in the README. A first pass over 86 of them showed that the recorder failed on two things (`x[i] += 1` in Python 3.8 and `subTest`). I fixed both, changed nothing about how the trail is chosen, and measured all 100 again from the start.

"Error message" counts the lines of the project that the traceback shows. The trail includes them, because the answer of `why` does too.

Run it yourself (Docker needed, about an hour, 2 to 3 GB per container while it runs):

```sh
uv run --with datasets python -c "import datasets, json; json.dump([dict(b) for b in datasets.load_dataset('princeton-nlp/SWE-bench_Verified', split='test')], open('bench/swebench_verified.json', 'w'), default=str)"
python bench/localise.py --out results/unseen.json --jobs 4 $(cat bench/unseen.txt)
python bench/summary.py results/unseen.json
```
