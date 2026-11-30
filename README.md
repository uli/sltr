# SLTR (Super Long Term Review)

SLTR is a set of tools to review patches, Git commits and commit ranges with a focus on detecting
regressions and anomalies in backports of Linux kernel patches.

It uses a `llama.cpp` LLM server as the backend. The server must be run with the `-sp` option,
otherwise SLTR may not be able to parse the output correctly (depends on the model).

## Requirements

On Debian-like systems, install the following packages:

```bash
sudo apt install python3-git python3-requests universal-ctags python3-docstring-parser silversearcher-ag
```

## Usage

### Review a range of commits and produce a report of the findings in HTML format:

```bash
python review_to_html.py \
        -c 200,200 \            # perform two reviews, each with 200 lines of diff context
        --qwen35 \              # use defaults for Qwen 3.5 (see --help for other options)
        -o output.html \        # path to HTML output file
        --host <server> \       # llama.cpp server host name
        --port <port> \         # llama.cpp server port
        --repo <directory> \    # path to git repository to review
        --max_tokens 90000 \    # maximum LLM context size
        --tag_file <tag file> \ # ctags tag file for the git repository under review
        -vv                     # show what's going on
        <start>..<end>          # git commit range to review
```

**Note:** The above command will also create a directory `output` that contains the raw output as
well as output split into prompt, CoT and answer for each commit. These files are used to resume
aborted runs without re-reviewing all commits. They also allow for inspection of the results for
debugging or further processing (e.g. verification or training).

### Review a single commit and print the result to stdout:

```bash
python review_commit.py \
        -U 200 \                # use 200 lines of diff context
        [host/port/repo/tokens options as above] \
        <hash>                  # single commit hash
```

### Review a patch in a file and write the response to stdout:

```bash
python review.py \      
        [host/port/repo/tokens options as above] \
        <patch file>
```

Run any of the tools with `--help` to find out about other options, e.g. for customizing the user
and system prompts.

### Config file

The command-line parameters can also be read from a config file given with `--config`,
e.g. `--config bla.conf`. The file contains `key=value` lines using the option names
(without the leading `--`); lines starting with `#` or `;` are comments, e.g.:

```conf
host = myserver
port = 8080
max_tokens = 90000
qwen35 = true
```

Values given on the command line take precedence over those in the config file.

## Prompt structure

The prompts used consist of a system prompt (set via `--system_prompt`), a header
(`--review_pre`), the patch under review and a footer (`--review_post`).

The tool uses prompts for patch review by default and, if given the right
model default option, appropriate system prompts and format options.

The default prompts can be found in the `prompts` directory.

## Corrections

The tool implements a method to correct frequently encountered
model-idiosyncratic errors using a "corrections" mechanism. The corrections
consist of a dictionary with replacements that are substituted on the fly for any of a
list of erroneous generations.

Typical entries include phrases that precede hallucinations, and phrases that
indicate that the model is caught in a loop. In the default corrections used
for some models the hallucination indicators are replaced with tool call
prologs, and the loop indicators are replaced with end-of-CoT markers.

See the `corrections_*.txt` files in `prompts/` for concrete examples.

## Code inspection

Providing the LLM with code inspection tools is essential to achieve good
results in patch triage and review. There are two kinds of tools provided
for that purpose.

If your model can handle it the recommendation is to exclusively rely on the
tools `grep_code` and `get_excerpt`. They are implemented via Git and do not
require creation and updating tag files or keeping your tree in a clean
state. (This is the default when using `--qwen38`.)

If you want to use tag tools (default for Qwen 3.5, 3.6) you have to provide a tag file for
the `cliptags.sh` script.

The review_commit.py and review_to_html.py scripts have the option `--update_tags` that
automatically generates the tag file from the kernel repository specified in the `--repo` option
using `ctags-universal`.

When manually creating the tag file the following command must be used:

```bash
cd <kernel path>
ctags-universal --fields=+Sne -o <something>.tags -R .
```

In either case the file must be provided to SLTR tools as a command line option:

```bash
--tag_file <kernel path>/<something>.tags
```

Don't forget to make sure that the kernel tree checked out is clean and the
right one for the patches you want to have reviewed!

Use of `semcode` is supported but not recommended as the output is often
incomplete and inaccurate.

## Inference parameters

In general the server defaults specified on the `llama-server` command line are used for inference.

Some model defaults (`--gpt`, `--phi`, `--qwen3*` and `--gemma`) override the sampling
parameters (`temperature`, `top_p`, `min_p` etc.) with ones known to work for the respective model.

You can modify any parameter manually using the `--overrides` option, followed by a dictionary with
the names and values of the server options you want to change. Example:

```bash
--overrides '{"temperature": 0.8, "top_k": 20}'
```

## llama.cpp router mode

If your llama.cpp service is running in router mode you have to specify a
model defined in your setup via overrides:

```bash
--overrides '{"model": "gemma-4-26B"}'
```

## Notes

SLTR does not use chat templates (jinja). You have to make sure to use command line options to
select the correct prompt format defaults or to manually specify the format appropriate for the
model you're using.

By default certain pieces of information from the commit are filtered because they lead models to
use shortcuts, saying for instance "This looks broken, but it was signed off by J. Random Hacker,
so it must be correct." If you don't want that use the --no_filter option.
