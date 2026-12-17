# SPDX-FileCopyrightText: 2026 Ulrich Hecht <uli@fpond.eu>
# SPDX-License-Identifier: GPL-2.0-or-later

# Review a range or list of commits.
# Writes logs of all reviews as plain text to a directory and generates an
# HTML report of all results.
# Can process a text file with commit hashes or a git range.

from concurrent.futures import ThreadPoolExecutor
from review_commit import *
from git import Repo
from tmux import *
import requests
import atexit
import random
import json
import html

router = ThreadRoutedStderr(sys.stderr)
tmux_panes = []

def props(args):
    # XXX: not implemented for vLLM
    try:
        if args.vllm == True:
            r = requests.get(url(args.host, args.port) + '/v1/models')
        else:
            r = requests.get(url(args.host, args.port) + '/props')
    except Exception as e:
        sys.stderr.write('Failed to connect to server: ' + str(e) + '\n')
        sys.exit(2)

    return json.dumps(json.loads(r.text), indent=2)

def htmlize(s):
    def start_color(tag, col):
        nonlocal s
        s = s.replace(html.escape(tag), f'<span style="color: {col}">' + html.escape(tag))
    def end_color(tag):
        nonlocal s
        s = s.replace(html.escape(tag), html.escape(tag) + '</span>')

    s = html.escape(s)

    for c in ['<|tool_response>', '<tool_response>', '[TOOL_RESULTS]']:
        start_color(c, 'cyan')
    for c in ['<tool_response|>', '</tool_response>', '[/TOOL_RESULTS]']:
        end_color(c)

    # XXX: GLM tool calls don't have an end tag
    for c in ['<|tool_call>', '<tool_call>']:
        start_color(c, 'green')
    for c in ['<tool_call|>', '</tool_call>']:
        end_color(c)
    for c in ['\n**', ' **']:
        start_color(c, 'green')
    for c in ['** ', '**\n', '**,', '**.', '**:', '**;']:
        end_color(c)
    if s.startswith('**'):
        s = '<span style="color: green">' + s

    s = re.sub(html.escape('(</?[|a-z_=]+>)'), r'<span style="color: magenta">\1</span>', s)
    return s

def write_html(file, hdr, body, footer):
    with open(file, 'w') as f:
        f.write(hdr + body + footer)

def get_review(args, repo, dumpdir, hash, count, context):

    prefix = os.path.join(dumpdir, f'{hash}_{count}_')

    try:
        cot = open(prefix + 'cot.txt', 'r').read()
        answer = open(prefix + 'answer.txt', 'r').read()
        verdict = int(open(prefix + 'verdict.txt', 'r').read())
        fp = open(prefix + 'prompt.txt', 'r').read()
        output = open(prefix + 'raw.txt', 'r').read().replace(fp, '')
        return cot, answer, verdict, fp, output
    except FileNotFoundError:
        if args.tmux:
            pane = alloc_pane(tmux_panes)
            # redirect stderr to the next pane
            router.set_stream(pane.handle)

        log(1, f'\033[1mReview {count}:\033[0m\n')
        args.diff_lines = context # XXX: racy!
        cot, answer, verdict, fp, output = review_hash(args, repo, hash)

        try:
            with open(prefix + 'raw.txt', 'w') as f:
                f.write(fp + output)
            with open(prefix + 'prompt.txt', 'w') as f:
                f.write(fp)
            with open(prefix + 'cot.txt', 'w') as f:
                f.write(cot)
            with open(prefix + 'answer.txt', 'w') as f:
                f.write(answer)
            with open(prefix + 'verdict.txt', 'w') as f:
                f.write(str(verdict))
        except TypeError:
            # some of these may not exist if the review failed
            pass

        if args.tmux:
            pane.free()

        return cot, answer, verdict, fp, output

if __name__ == '__main__':
    parser = gitargs()
    parser.add_argument('-c', '--contexts', type=str, default="50,100,200",
                        help='list of diff context sizes to review')
    parser.add_argument('-j', '--jobs', type=int, default=1,
                        help='number of reviews to run in parallel')
    parser.add_argument('--header', type=str, default='SLTR Review', help='report headline')
    parser.add_argument('--link_cot', action='store_true',
                        help='link to CoT instead of inlining it')
    parser.add_argument('--randomize', action='store_true',
                        help='randomize commit order')
    parser.add_argument('--no_report', action='store_true',
                        help='do not produce report file')
    parser.add_argument('--tmux', action='store_true',
                        help='use tmux to separate job outputs')
    parser.add_argument('range', type=str, nargs=1,
                        help='git commit range or file with list of commits')
    args = parse_with_config(parser)

    apply_git_args(args)

    if args.out == '/dev/stdout':
        sys.stderr.write('ERROR: must specify output file\n')
        sys.exit(8)

    if args.jobs < 1:
        sys.stderr.write('ERROR: number of jobs must be at least 1\n')
        sys.exit(9)

    html_path = os.path.join(args.ai_path, 'html')

    def load_html(file):
        with open(os.path.join(html_path, file)) as f: return f.read()

    review_header = load_html('review_header.html')
    review_footer = load_html('review_footer.html')
    review_apply  = load_html('review_apply.html')
    review_check  = load_html('review_check.html')
    review_reject = load_html('review_reject.html')
    review_fail   = load_html('review_fail.html')
    review_commit = load_html('review_commit.html')
    review_review = load_html('review_review.html')
    
    review_apply = review_apply.replace('>APPLY<', f'>{args.verdicts[0]}<')
    review_check = review_check.replace('>CHECK<', f'>{args.verdicts[1]}<')
    review_reject = review_reject.replace('>REJECT<', f'>{args.verdicts[2]}<')

    body = ''

    hdr = review_header.replace('{page_header}', f'{args.header} <code>{args.range[0]}</code>')

    with open(args.review_pre) as f:
        pr = f.read()
    with open(args.review_post) as f:
        pr += '\n[...]\n' + f.read()
        
    dumpdir = args.out.replace('.html', '')
    os.makedirs(dumpdir, exist_ok=True)

    hdr = hdr.replace('{prompt}', pr).replace('{props}', props(args)).replace('{overrides}', str(args.overrides))
    if args.system_prompt is not None:
        sp = html.escape(args.system_prompt)
    else:
        sp = '(empty)'
    hdr = hdr.replace('{system_prompt}', sp)

    repo = Repo(args.repo)

    contexts = [int(x) for x in args.contexts.split(',')]

    body += '<tr>'
    for c in contexts:
        body += '<td width="80px">' + str(c) + ' lines</td>\n'
    body += '</tr>'

    if os.path.exists(args.range[0]):
        # file with commit list
        with open(args.range[0], 'r') as f:
            git_log = f.read().strip()
    else:
        # commit range
        git_log = repo.git.log('--oneline', args.range)

    git_log = git_log.split('\n')

    if args.randomize == True:
        random.shuffle(git_log)

    if args.tmux:
        tmux_panes = open_tmux_panes(args.jobs)
        atexit.register(close_tmux_panes, tmux_panes)
        sys.stderr = router

    executor = ThreadPoolExecutor(max_workers=args.jobs)
    reviews = {}

    for l in git_log:
        if ' ' in l:
            hash, title = l.split(' ', 1)
        else:
            hash, title = repo.git.show('-s', '--oneline', l).split(' ', 1)

        count = 0
        for context in contexts:
            if context != 0:
                reviews[(hash, count)] = executor.submit(
                    get_review, args, repo, dumpdir, hash, count, context)
            count += 1

    try:
        for l in git_log:

            if ' ' in l:
                hash, title = l.split(' ', 1)
            else:
                hash, title = repo.git.show('-s', '--oneline', l).split(' ', 1)

            body += '<tr>'

            log(1, f'\033[33m{hash}\033[0m {title}\n')

            results = ''
            count = 0
            for context in contexts:
                if context == 0:
                    count += 1
                    continue

                prefix = os.path.join(dumpdir, f'{hash}_{count}_')
                cot, answer, verdict, fp, output = reviews[(hash, count)].result()

                verify = ''

                if '<tool_call>' in cot or '[TOOL_CALLS]' in cot or '<|tool_call>' in cot:
                    verify += '<sup>T</sup>'

                # add a marker showing the result of verification, if there is any
                for i in ['1', '2']:
                    try:
                        #print(prefix + f'verify{i}.txt')
                        with open(prefix + f'verify{i}.txt', 'r') as f:
                            verify_text = f.read().split('===')[-1]
                            print(verify_text)
                            if 'GOOD_JOB' in verify_text:
                                verify += '+'
                            elif 'NEEDS_IMPROVEMENT' in verify_text:
                                verify += 'o'
                            elif 'COMPLETELY_BOGUS' in verify_text:
                                verify += '-'
                    except:
                        # completely optional
                        pass

                if verdict == APPLY:
                    body_add = review_apply
                elif verdict == CHECK:
                    body_add = review_check
                elif verdict == REJECT:
                    body_add = review_reject
                else:
                    body_add = review_fail

                body_add = body_add.replace('</button', verify + '</button')
                body += body_add

                new_result = review_review.replace('{answer}', htmlize(answer))

                if args.link_cot:
                    new_result = new_result.replace('{cot}',
                        f'<a href="{prefix}cot.txt">CoT</a>')
                else:
                    new_result = new_result.replace('{cot}', htmlize(cot))

                results += new_result


                count += 1

            body += review_commit.replace('{hash}', hash).replace('{title}', title)

            body += '</tr><tr>'
            body += f'<td colspan="{len(contexts)+2}">{results}</td>'
            body += '</tr>'

            if args.no_report == False:
                write_html(args.out, hdr, body, review_footer)
    except KeyboardInterrupt:
        # immediate exit
        if args.tmux:
            close_tmux_panes(tmux_panes)
        os._exit(130)

    executor.shutdown()


    sys.exit(0)
