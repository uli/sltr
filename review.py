# SPDX-FileCopyrightText: 2026 Ulrich Hecht <uli@fpond.eu>
# SPDX-License-Identifier: GPL-2.0-or-later

# Implements review prompt preparation and communication with the LLM server.
# Can be run from the commandline with a text file as argument.

from tool import TOOL_REGISTRY, register_tools, define_tools
import subprocess
import argparse
import requests
import inspect
import pathlib
import json
import ast
import sys
import os
import re

# filter lines matching a regex from a multi-line string
def grep_v(s, rex):
    out = ''
    for l in s.split('\n'):
        if re.search(rex, l) is None:
            out += l + '\n'
    return out

def url(host, port):
    return f'http://{host}:{port}'

def count_tokens(args, prompt):
    _url = url(args.host, args.port)

    req = {}
    if 'model' in args.overrides:
        req['model'] = args.overrides['model']

    if args.vllm == True:
        req['prompt'] = prompt
    else:
        req['content'] = prompt

    try:
        r = requests.post(_url + '/tokenize',
            json=req)
    except requests.exceptions.ConnectionError as e:
        log(0, f'Failed to connect to server: {e}')
        sys.exit(12)

    if r.status_code == 404:
        # Strata only has a token count call in the messages API, which is
        # better than nothing.
        # If that doesn't work either we just guess.
        try:
            r = requests.post(_url + '/v1/messages/count_tokens',
                json = {"messages": [{"role": "user", "content": prompt}]})
            return r.json()['input_tokens']
        except:
            # last resort
            return int(len(prompt) / 4)

    elif r.status_code != 200:
        try:
            log(0, f'Tokenize request error {r.status_code}: {r.json()}')
        except requests.exceptions.JSONDecodeError:
            log(0, f'Tokenize request error {r.status_code}, invalid response')
        sys.exit(9)

    return len(r.json()['tokens'])

def apply_template(args, s):
    for i in range(len(args.branches)):
        s = s.replace(f'{{branch_{i}}}', args.branches[i])
    s = s.replace('{branches}', ', '.join(args.branches))
    return s

def complete(args, content, related, input_syntax='diff', syntax='diff', rela_text=None):
    """Assembles a prompt and sends it to complete_raw() for completion."""
    if rela_text is None:
        rela_text = 'Here are some related patches that can be used for reference:'

    if args.raw == True:
        prompt = content
        prompt_related = ''
        prompt_post = ''
    else:
        with open(args.review_pre) as f:
            rp = f.read()
            if args.no_prompt_comments == False:
                rp = grep_v(rp, '^#')
            prompt = apply_template(args, rp)

        prompt += f'```{input_syntax}\n'

        if args.no_filter == False:
            # remove stuff that the LLM is not supposed to consider,
            # such as any kind of endorsement by developers or maintainers
            # Yes, you have to even scrub "Link:" tags; in one case the LLM
            # reverse-engineered the name of the author from a URL.
            # XXX: make this regex a command-line option
            filtered_content = grep_v(content,
                r'(^    [A-Z][a-z-]*-by: |^    Cc: stable|^    Fixes: |^    Closes: |^    Link: |^Author: )')

            # filter backport notes
            # Backport notes often contain important information required to
            # analyze the patch correctly (so we can't simply remove them), but
            # they also often contain names. This filter removes text until the
            # first colon, assuming that that's where a name would live.
            filtered_content = re.sub(r'^(    \[)[A-Za-z@. ]*: (.*?\])$', '\\1\\2', filtered_content, flags=re.DOTALL | re.MULTILINE)

            prompt += filtered_content
        else:
            prompt += content

        prompt += '```\n'

        # assemble related patches (if any) into a prompt fragment
        have_related = False
        prompt_related = ''

        for rel in related:
            prompt_related += '\n'

            if have_related == False:
                prompt_related += f'{rela_text}\n\n'
                have_related = True

            prompt_related += f'```\n{rel}```\n'

        with open(args.review_post) as f:
            rp = f.read()
            if args.no_prompt_comments == False:
                rp = grep_v(rp, '^#')
            prompt_post = apply_template(args, rp)

    # assemble final prompt
    final_prompt = args.prompt_format.replace('{prompt}', prompt + prompt_related + prompt_post)
    if args.system_prompt is not None:
        final_prompt = args.system_prompt_format.replace('{prompt}', args.system_prompt) + final_prompt

    toks = count_tokens(args, final_prompt)

    if toks > args.max_tokens:
        # Try again without related patches
        final_prompt = args.prompt_format.replace('{prompt}', prompt + prompt_post)
        toks = count_tokens(args, final_prompt)
        if toks > args.max_tokens:
            # Give up.
            # XXX: We might want to retry with less context.
            return final_prompt, None

    log(3, f'\033[2m{final_prompt}\033[0m\n')
    log(1, f'\033[35m{toks} prompt tokens\033[0m\n')

    return final_prompt, complete_raw(args, final_prompt, n_predict=args.max_tokens - toks)

def execute_tool_calls(args, calls, registry=TOOL_REGISTRY):
    """Dispatches a tool call to the Python implementations."""
    results = []

    # Not sure how much sense it makes to parse more than one function call
    # per tool call. I have seen models generate that, but there is no
    # proper way to respond to it, AFAIK.
    # Anyway, it can happen, so we deal with it.

    for call in calls:
        func_name = call['function']
        params = call['parameters']

        if func_name not in registry:
            results.append(f"ERROR: undefined function '{func_name}'")
            continue

        if 'branch' in params and params['branch'].strip() not in args.branches:
            results.append(f"ERROR: invalid branch '{params['branch'].strip()}'")
            continue

        func_params = inspect.signature(registry[func_name]).parameters
        if ('branch' not in params and
            'branch' in func_params and
            len(args.branches) == 1):
            params['branch'] = args.branches[0]

        try:
            result = registry[func_name](args, **params)
            results.append(result)
        except Exception as e:
            # error message may contain absolute paths, which are none of
            # the LLM's business
            err = str(e).replace(os.path.realpath(args.repo), '<repo>')
            results.append(f"ERROR: error executing '{func_name}': {err}")

    return results

def log_tool(s):
    log(2, f'\033[36m{s}\033[0m')

def parse_qwen3x_tool_call(text):
    func_pattern = re.compile(r'<function\s*=\s*([^>]+)\s*>\s*(.*?)\s*</function>', re.DOTALL)
    param_pattern = re.compile(r'<parameter\s*=\s*([^>]+)\s*>\n?(.*?)\n?</parameter>', re.DOTALL)

    results = []
    for func_match in func_pattern.finditer(text):
        func_name = func_match.group(1).strip()
        body = func_match.group(2)

        parameters = {}
        for param_match in param_pattern.finditer(body):
            param_name = param_match.group(1).strip()
            param_value = param_match.group(2)
            parameters[param_name] = param_value

        results.append({
            'function': func_name,
            'parameters': parameters
        })

    return results

def handle_qwen3x_tool_call(args, final_prompt, n_predict, output):
    # supports Qwen 3.5/3.6
    try:
        tool_call = output.split('<tool_call>')[-1]
        calls = parse_qwen3x_tool_call(tool_call.split('</tool_call>')[0])

        if len(calls) != 1:
            response = "ERROR: There must be exactly one function call per tool call."
        else:
            response = execute_tool_calls(args, calls)[0]
    except:
        response = "ERROR: Failed to parse tool call."

    ct = count_tokens(args, final_prompt + output + response)
    if ct > args.max_tokens * args.budget_tool:
        response = "ERROR: Tool output size exceeds token budget."
    else:
        log(3, f'\n\033[35m{args.max_tokens-ct} tokens left\033[0m\n')

    # XXX: Sometimes generation stops around tool calls. Often it
    # stops after the tool response, which seemingly can be
    # mitigated by adding the <think> tag to the response. Sometimes
    # it stops in the middle of generating the actual tool call. No
    # idea what's going on there.
    tool_res = ('<|im_end|>\n<|im_start|>user\n<tool_response>\n' +
                response +
                '</tool_response>\n')

    if args.budget and args.report_budget:
        tool_res += f'{int(args.max_tokens*args.budget_reason - ct)} tokens left until context reset.\n'

    tool_res += '<|im_end|>\n<|im_start|>assistant\n<think>\n'

    output += tool_res
    log_tool(tool_res)

    # resume generation
    return output

def handle_mistral_tool_call(args, final_prompt, n_predict, output):
    # XXX: super-dodgy

    # We need to find out if the generation ended because of a tool call,
    # but there is no end tag for tool calls.
    # Tool calls seem to always be written on a single line, though,
    # so we check if the last line contains the start tag.
    tool_call = output.split('\n')[-1]
    if '[TOOL_CALLS]' in tool_call:
        name = 'unknown'

        if (tool_call.count('[TOOL_CALLS]') > 1 or
            tool_call.count('[ARGS]') > 1):
            response = 'ERROR: Multiple tool calls not allowed.'
        elif (tool_call.count('[TOOL_CALLS]') < 1 or
            tool_call.count('[ARGS]') < 1):
            response = 'ERROR: Invalid tool call syntax.'
        else:
            try:
                tool_call = tool_call.split('[TOOL_CALLS]')[-1]
                name, _args = tool_call.split('[ARGS]')
                # XXX: only one argument supported
                _args = _args.split('"')[-2]
                response = execute_tool_calls(args,
                    [{'function': name, 'parameters': {'identifier': _args}}])[0]
            except:
                response = 'ERROR: Failed to parse tool call.'

        if count_tokens(args, final_prompt + output + response) > args.max_tokens * args.budget_tool:
            response = "ERROR: Tool output exceeding token budget."

        # The tool response is supposed to be wrapped in json, but I
        # think that the heavy quoting required would transform the text so
        # much that it would be detrimental to the quality of the output.
        # So we simply don't do it.
        tool_res = '[TOOL_RESULTS] [{"name": "' + name + '", "content": "' + response + '"}][/TOOL_RESULTS][THINK]'

        output += tool_res
        log_tool(tool_res)
        # resume generation
        return output
    else:
        # not a tool call -> end of text
        log(2, '\n')
        return None

def handle_glm_tool_call(args, final_prompt, n_predict, output):
    try:
        tool_call = output.split('<tool_call>')[-1]
        name, _args = tool_call.split('<arg_key>', 1)

        call = { 'function': name, 'parameters': {} }
        for arg in _args.split('<arg_key>'):
            ident, value = arg.split('<arg_value>')

            ident = ident.split('</arg_key>')[0]
            value = value.split('</arg_value')[0]

            call['parameters'][ident] = value

        response = execute_tool_calls(args, [call])[0]

        if count_tokens(args, final_prompt + output + response) > args.max_tokens * args.budget_tool:
            response = "ERROR: Tool output exceeding token budget."

    except:
        response = 'ERROR: Failed to parse tool call.'

    tool_res = '<|observation|>\n<tool_response>\n' + response + '</tool_response>\n<|assistant|>\n<think>'

    output += tool_res
    log_tool(tool_res)

    # resume generation
    return output

def handle_gemma_tool_call(args, final_prompt, n_predict, output):
    try:
        tool_call = output.split('<|tool_call>')[-1]
        name, _args = tool_call.split('{', 1)
        name = name[5:]
        call = {
            'function': name,
            'parameters': {}
        }
        # XXX: breaks when there is a comma in a string literal
        for arg in _args.split(','):
            arg_name, val = arg.split(':')
            if val.startswith('<|"|>'):
                val = val.split('<|"|>')[1]
            else:
                val = float(val)
            call['parameters'][arg_name] = val

        response = execute_tool_calls(args, [call])[0]

        if count_tokens(args, final_prompt + output + response) > args.max_tokens * args.budget_tool:
            response = "ERROR: Tool output exceeding token budget."

    except Exception as e:
        response = f"ERROR: failed to parse tool call: {e}"

    tool_res = '<|tool_response><|"|>' + response + '<|"|><tool_response|>\n<|channel>thought'

    output += tool_res
    log_tool(tool_res)

    # resume generation
    return output

def is_looping(s, min_len=32, min_repeats=10, max_len=1024):
    """
    Checks if a string ends with a pattern at least min_len characters long
    repeating at least min_repeats times.
    """
    for i in range(min_len, min(max_len, len(s) // min_repeats)):
        if s.endswith(s[-i:] * min_repeats):
            return True
    return False

def correct_log(wrong, correct):
    # strike out wrong output
    log(2, '\b' * len(wrong) + f'\033[9m{wrong}\033[0m')
    # corrected output in red
    log(2, f'\033[31m{correct}\033[0m')
    sys.stderr.flush()

tool_tags = {
    "qwen": ("</tool_call>", handle_qwen3x_tool_call),
    "mistral": ("</s>", handle_mistral_tool_call),
    "glm": ("</tool_call>", handle_glm_tool_call),
    "gemma": ("<tool_call|>", handle_gemma_tool_call),
}

class RestartComplete(Exception): pass

def complete_raw(args, final_prompt, n_predict=131072, output=''):
    """
    Sends a prompt to the server for completion, monitoring the output to handle
    tool calls and exceptions
    """

    while True:
        try:
            def replace_tail(wrong, correct):
                nonlocal output
                correct_log(wrong, correct)
                output = output[:-len(wrong)] + correct

            toks = count_tokens(args, final_prompt + output)

            stop_tags = ['</resume_context>']
            try:
                stop_tags.append(tool_tags[args.tool_format][0])
            except KeyError:
                pass

            try:
                if args.vllm == False:
                    # llama.cpp API
                    r = requests.post(url(args.host, args.port) + '/completion',
                        json={
                            'prompt': final_prompt + output,
                            'n_keep': 0,
                            'n_predict': args.max_tokens - toks,
                            'cache_prompt': True,
                            'stream': True
                        } | args.overrides, stream=True)
                else:
                    # vLLM API
                    # XXX: we may have to translate some overrides
                    r = requests.post(url(args.host, args.port) + '/v1/completions',
                        json={
                            'prompt': final_prompt + output,
                            'max_tokens': args.max_tokens - toks,
                            'cache_prompt': True,
                            'stream': True,
                            'skip_special_tokens': False,
                            'spaces_between_special_tokens': False,
                            'extra_body': args.overrides,
                        }, stream=True)

                    if r.status_code != 200:
                        return output + f"\nABORT: Request error {r.status_code}: {r.json()}"

            except Exception as e:
                return output + f"\nABORT: Failed to send request: {e}\n"

            for line in r.iter_lines():
                try:
                    if args.vllm == False:
                        # llama.cpp response
                        if line.startswith(b'data:'):
                            js = json.loads(line[6:])
                            output += js['content']
                            toks += 1
                            if args.verbose > 1:
                                sys.stderr.write(js['content'])
                                sys.stderr.flush()
                    else:
                        # vLLM response
                        if line.startswith(b'data: [DONE]'):
                            break
                        if line.startswith(b'data:'):
                            text = json.loads(line[6:].decode('utf-8'))['choices'][0]['text']
                            output += text
                            toks += 1
                            if args.verbose > 1:
                                sys.stderr.write(text)
                                sys.stderr.flush()
                except KeyError:
                    return output + f"\nABORT: Failed to parse server response: {line}\n"

                # Detect tokens we need to act upon in the tail of the output and
                # strip excess generations following them.
                # Simply checking if the output ends with these tokens has turned
                # out to be insufficient because of MTP (or perhaps other effects
                # I'm not aware of).
                # (Using the "stop" API parameter doesn't work because it doesn't
                # tell us what the token stopped at actually is.)
                tail = output[-32:]
                for tag in stop_tags:
                    if tag not in tail:
                        continue
                    output = output[:output.rfind(tag) + len(tag)]

                if args.budget == True and output.endswith('</resume_context>'):
                    resume_context = output.split('<resume_context>')[-1].split('</resume_context>')[0]
                    if '<resume_context>' in final_prompt:
                        fpp = final_prompt.split('<resume_context>', 1)[0]
                        fps = final_prompt.split('</resume_context>', 1)[1]
                        final_prompt = fpp + '<resume_context>' + resume_context + '</resume_context>' + fps
                    else:
                        final_prompt += f'\n\n{args.end_think}\n\nI am resuming a previous run. This is the context from which I will continue my reasoning:\n\n<resume_context>\n'
                        final_prompt += resume_context
                        final_prompt += f'\n</resume_context>\nI will now continue my analysis.\n\n{args.think}\n'

                    log(2, f'\033[32m{final_prompt}\033[0m')

                    if count_tokens(args, final_prompt) > args.max_tokens * args.budget_reason:
                        err_msg = '\nABORT: giving up, prompt exceeds reasoning threshold\n'
                        log(2, f'\033[31m{err_msg}\033[0m')
                        return output + err_msg

                    r.close()
                    output = ''
                    raise RestartComplete()

                elif args.budget == True and toks > args.max_tokens * args.budget_reason and '<resume_context>' not in output:
                    end_context = f'\n\nReasoning budget exhausted. I must give a condensed summary of my progress, enclosed in <resume_context> </resume_context> tags, that will allow me to continue the task.\n\n{args.end_think}\n\n<resume_context>\n'
                    log(2, f'\033[32m{end_context}\033[0m')
                    output += end_context
                    r.close()
                    raise RestartComplete()

                # terminate Phi-4 rambling early
                if output.count('produce final answer') > 20:
                    return output + "\nABORT: excessive rambling\n"
                # terminate endless repetition
                if is_looping(output):
                    return output + f"\nABORT: endless generation\n"

                # CoT corrections
                for correct, wrongs in args.corrections.items():
                    for wrong in wrongs:
                        if output.endswith(wrong):
                            if correct.startswith('APPEND:'):
                                log(2, f'\033[32m{correct[7:]}\033[0m')
                                sys.stderr.flush()
                                output += correct[7:]
                            else:
                                replace_tail(wrong, correct)
                            r.close()
                            raise RestartComplete()

                try:
                    tag, handler = tool_tags.get(args.tool_format)
                    if tag and output.endswith(tag):
                        r.close()
                        new_output = handler(args, final_prompt, n_predict, output)
                        if new_output is None:
                            return output
                        else:
                            output = new_output
                            raise RestartComplete()
                except TypeError:
                    # no tool call handler
                    pass

                # Workaround for Gemma 4 which sometimes erroneously continues with the answer
                # instead of a tool call after <channel|>.
                # This is a bit more convoluted that I wish it would be because we don't want
                # to preemptively generate a <|tool_call> tag because that means we would
                # have to reprompt twice (instead of once) for each call. So we wait until the
                # model actually screwed up and correct it after the fact.
                if args.gemma == True:
                    last_line = output.split('\n')[-1]
                    # We are looking for lines that say "Let me use tool blabla<channel|>Okay, I'm done."
                    # i.e. lines that suggest the model intended to call a tool but failed.
                    if '<channel|>' in last_line and not last_line.endswith('<channel|>') and not '<|tool_call>' in last_line:
                        before, after = last_line.split('<channel|>', 1)
                        # Check for keywords ahead of the end-of-channel tag that suggest a tool call.
                        for kw in [' search ', ' check', ' try ', ' find ', 'definition', 'verify',
                                   ' use ', "et's see", 'implementation', 'defined']:
                            if kw in before:
                                # Scrap everything after the end-of-channel tag and insert a tool call instead.
                                # (The model will reliably fill in the details.)
                                replace_tail(after, '<|tool_call>')
                                r.close()
                                raise RestartComplete()

                # Gemma 4 sometimes ends its turn without closing the thinking channel, thus depriving
                # us of a proper answer. Detect and fix it.
                if args.gemma == True and output.endswith('<turn|>'):
                    last_channel = output.split('<|channel>thought')[-1]
                    if '<channel|>' not in last_channel:
                        replace_tail('<turn|>', '<channel|>')
                        r.close()
                        raise RestartComplete()

        except RestartComplete:
            continue

        break

    log(2, '\n')

    return output

log_args = None
def log(min, s):
    if log_args.verbose >= min:
        sys.stderr.write(s)

def _config_bool(s):
    """Interpret a config file string as a boolean."""
    s = s.strip().lower()
    if s in ('1', 'true', 'yes', 'on', 'y', 't'):
        return True
    if s in ('0', 'false', 'no', 'off', 'n', 'f', ''):
        return False
    raise ValueError(f'cannot interpret {s!r} as a boolean')

def load_config(config_file):
    """Read key=value parameters from a config file.
    Blank lines and lines starting with # or ; are ignored."""
    config = {}
    with open(config_file) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or line.startswith(';'):
                continue
            if '=' not in line:
                continue
            key, value = line.split('=', 1)
            config[key.strip()] = value.strip()
    return config

def apply_config(parser, config_file):
    """Use parameters from a config file as defaults for the parser.
    Values given on the command line take precedence over the config file."""
    try:
        config = load_config(config_file)
    except Exception as e:
        sys.stderr.write(f'Failed to read config file {config_file}: {e}\n')
        sys.exit(5)

    for action in parser._actions:
        if action.dest in ('config', 'help'):
            continue
        if action.dest not in config:
            continue
        if isinstance(action.default, list):
            # append/extend options accumulate a list; not settable from a
            # single config value
            continue
        val = config[action.dest]
        if action.type is not None:
            conv = action.type
        elif action.const is True or isinstance(action.default, bool):
            conv = _config_bool
        elif isinstance(action.default, int):
            conv = int
        elif isinstance(action.default, float):
            conv = float
        else:
            conv = None
        if conv is not None:
            try:
                val = conv(val)
            except Exception as e:
                sys.stderr.write(f'Invalid value for {action.dest} in config file {config_file}: {e}\n')
                sys.exit(5)
        action.default = val

def parse_with_config(parser):
    """Parse command-line arguments, allowing them to be provided from a
    config file via --config. Command-line values take precedence over
    config file values."""
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument('--config', type=str, default=None)
    pre_args, _ = pre_parser.parse_known_args()
    if pre_args.config is not None:
        apply_config(parser, pre_args.config)
    return parser.parse_args()

def stdargs():
    """Returns an argument parser with the arguments common to all scripts."""
    ai_path = pathlib.Path(__file__).parent.absolute()

    parser = argparse.ArgumentParser(
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)

    parser.add_argument('--config', type=str, default=None,
                        help='config file with command-line parameters (key=value)')
    parser.add_argument('--host', type=str, default='localhost', help='LLM server hostname')
    parser.add_argument('--port', type=int, default=8080, help='LLM server port')
    parser.add_argument('--review_post', type=str, default=None, help='review footer text file')
    parser.add_argument('--review_pre', type=str, default=None, help='review header text file')
    parser.add_argument('--max_tokens', type=int, default=22000, help='maximum number of prompt tokens')
    # format defaults are for Qwen-QwQ
    parser.add_argument('--prompt_format', type=str, default='<|im_start|>user\n{prompt}<|im_end|>\n<|im_start|>assistant\n<think>',
                        help='template for prompt formatting')
    parser.add_argument('--system_prompt_format', type=str, default='<|im_start|>system\n{prompt}<|im_end|>',
                        help='template for system prompt formatting')
    parser.add_argument('--system_prompt', type=str, default=None, help='system prompt text file')
    parser.add_argument('-t', '--tag_file', type=str, default=None, help='tag file for tool calls')
    parser.add_argument('--update_tags', action='store_true', help='run ctags-universal to update the tag file')
    parser.add_argument('--r1', action='store_true', help='use format defaults for R1 models')
    parser.add_argument('--gpt', action='store_true', help='use format defaults for GPT-OSS models')
    parser.add_argument('--phi', action='store_true', help='use format defaults for Phi-4 models')
    parser.add_argument('--glm', action='store_true', help='use format defaults for GLM models with tool calls')
    parser.add_argument('--qwen35', action='store_true', help='use format defaults for Qwen 3.5 models with tool calls')
    parser.add_argument('--qwen36', action='store_true', help='use format defaults for Qwen 3.6 models with tool calls')
    parser.add_argument('--qwen38', action='store_true', help='use format defaults for Qwen 3.8 models with tool calls')
    parser.add_argument('--mistral', action='store_true', help='use format defaults for Mistral models with tool calls')
    parser.add_argument('--gemma', action='store_true', help='use format defaults for Gemma models with tool calls')
    parser.add_argument('--vllm', action='store_true', help='Send vLLM-compatible requests')
    parser.add_argument('--nothink', action='store_true', help='disable reasoning')
    parser.add_argument('--think', type=str, default='<think>', help='start-of-CoT tag')
    parser.add_argument('--end_think', type=str, default='</think>', help='end-of-CoT tag')
    parser.add_argument('--budget', action='store_true', help='enable reasoning budget enforcement')
    parser.add_argument('--budget_tool', type=float, default=0.95, help='max context fill for tool calls')
    parser.add_argument('--budget_reason', type=float, default=0.9, help='max context fill for reasoning')
    parser.add_argument('--report_budget', action='store_true', help='inform the LLM about the remaining token budget')
    parser.add_argument('--ai_path', type=str, default=ai_path, help='autoreview base directory')
    parser.add_argument('--no_filter', action='store_true', help='do not remove developer information from commit')
    parser.add_argument('--no_prompt_comments', action='store_true', help='do not remove lines starting with # from prompts')
    parser.add_argument('--raw', action='store_true', help='feed input directly to LLM, without header, footer or quote marks')
    parser.add_argument('--corrections', type=str, default=None, help='corrections file')
    parser.add_argument('--no_corrections', action='store_true', help='do not use default corrections')
    parser.add_argument('--overrides', type=str, default='{}', help='server parameter overrides')
    parser.add_argument('--semcode', action='store_true', help='use semcode for some tools')
    parser.add_argument('--semcode_force_macros', action='store_true', help='force use of semcode with macro tools')
    parser.add_argument('--update_semcode', action='store_true', help='run semcode-index to update the database')
    parser.add_argument('--branches', type=str, default='HEAD', help='git branches available to tools')
    parser.add_argument('--tools', type=str, default=None, help='tools available')
    parser.add_argument('-o', '--out', type=str, default='/dev/stdout', help='output file')
    parser.add_argument('-v', '--verbose', action='count', default=0, help='increase verbosity')
    parser.add_argument('-r', '--repo', type=str, default='.', help='path to git repository')

    return parser

def apply_format_args(args):
    """Processes complex options. Must be called to ensure all options have the desired effect."""
    global log_args
    log_args = args

    # replace {base} in the values of file path options with the base directory
    base = str(args.ai_path)
    for opt in ('review_pre', 'review_post', 'system_prompt', 'corrections'):
        if getattr(args, opt) is not None:
            setattr(args, opt, getattr(args, opt).replace('{base}', base))

    args.tool_format = 'none'
    args.system_prompt_file = None

    args.branches = args.branches.split(',')

    if args.no_corrections:
        # to stay consistent
        args.corrections = None

    # handle overrides
    try:
        args.overrides = ast.literal_eval(args.overrides)
    except Exception as e:
        log(0, f"Failed to parse overrides: {e}")
        sys.exit(5)

    def override(k, v, force=False):
        if force == True or k not in args.overrides:
            args.overrides[k] = v

    # load system prompt
    if args.system_prompt is not None:
        args.system_prompt_file = args.system_prompt
        with open(args.system_prompt) as f:
            args.system_prompt = f.read()
            if args.no_prompt_comments == False:
                args.system_prompt = grep_v(args.system_prompt, '^#')
    else:
        args.system_prompt = ''

    # model defaults

    def load_post(f):
        if args.review_post is None:
            args.review_post = os.path.join(args.ai_path, 'prompts', f)
    def load_pre(f):
        if args.review_pre is None:
            args.review_pre = os.path.join(args.ai_path, 'prompts', f)
    def load_sys(f):
        if args.system_prompt == '':
            file = os.path.join(args.ai_path, 'prompts', f)
            args.system_prompt_file = file
            with open(file) as f:
                args.system_prompt = f.read()
                if args.no_prompt_comments == False:
                    args.system_prompt = grep_v(args.system_prompt, '^#')
    def load_corrections(f):
        if args.corrections is None and args.no_corrections == False:
            args.corrections = os.path.join(args.ai_path, 'prompts', f)

    if args.r1:
        args.prompt_format = '<｜User｜>\n{prompt}<｜Assistant｜>\n<think>'
        load_post('review_post_r1.txt')

    elif args.gpt:
        args.prompt_format = '<|start|>user<|message|>{prompt}<|end|><|start|>assistant'
        args.end_think = '<|start|>assistant<|channel|>final<|message|>'
        args.system_prompt_format = '<|start|>system<|message|>\n{prompt}\n<|end|>\n'
        load_post('review_post_gptoss.txt')

        # tuned for gpt-oss-120b
        override('temperature', 0.6)
        override('top_p', 1.0)
        override('min_p', 0.0)
        override('top_k', 0)

    elif args.glm:
        args.prompt_format = '<|user|>{prompt}\n<|assistant|>\n<think>'
        args.end_think = '</think>'
        args.system_prompt_format = '[gMASK]<sop><|system|>{prompt}\n'

        load_sys('sysprompt_tool_glm.txt')
        load_post('review_post_tool_glm.txt')

        args.tool_format = 'glm'

    elif args.phi:
        load_sys('sysprompt_phi4.txt')
        load_post('review_post_phi4.txt')

        args.prompt_format = "<|user|>{prompt}<|end|><|assistant|><think>"

        # tuned for Phi-4-reasoning-plus
        override('temperature', 0.8)
        override('min_p', 0.0)
        override('top_k', 40)
        override('top_p', 0.95)

    elif args.qwen35 == True or args.qwen36 == True:
        # Same format as QwQ, but Qwen 3.5/3.6 doesn't like to think, so we need
        # to push it a bit.
        args.prompt_format = '<|im_start|>user\n{prompt}<|im_end|>\n<|im_start|>assistant\n<think>\nThe user'

        load_sys('sysprompt_tool_qwen35.txt')	# same for 3.5 and 3.6

        # Qwen 3.5 goes full conspiracy theory when it sees anything it
        # thinks is from the future...
        from datetime import datetime
        args.system_prompt = ("Current date: " + datetime.today().strftime('%Y-%m-%d') +
                              '\n' + args.system_prompt)

        if args.qwen35:
            load_post('review_post_tool_qwen35.txt')
        else:
            load_post('review_post_tool_qwen36.txt')

        if args.qwen36 == True:
            load_corrections('corrections_tool_qwen36.txt')

        args.tool_format = 'qwen'

        if args.qwen36 == True:
            override('temperature', 0.6)
            override('top_k', 20)
            override('top_p', 1.0)
        elif args.qwen35 == True:
            override('temperature', 1.0)
            override('top_k', 40)
            override('top_p', 1.0)

    elif args.qwen38 == True:
        load_sys('sysprompt_tool_qwen38_grep.txt')

        if args.tools is None:
            args.tools = 'grep_code,get_excerpt'

        load_post('review_post_tool_qwen38.txt')
        load_corrections('corrections_tool_qwen38.txt')

        args.tool_format = 'qwen'

        override('temperature', 1.0)
        override('min_p', 0.0)
        override('top_k', 20)
        override('top_p', 0.95)

    elif args.mistral == True:
        args.prompt_format = '[INST]{prompt}[/INST]\n[THINK]'
        args.think = '[THINK]'
        args.end_think = '[/THINK]'
        args.system_prompt_format = '{prompt}'

        load_sys('sysprompt_tool_mistral.txt')
        load_post('review_post_tool_mistral.txt')

        args.tool_format = 'mistral'

    elif args.gemma == True:
        args.prompt_format = "<|turn>user\n{prompt}<turn|>\n<|turn>model\n<|channel>thought\nThe user"
        args.end_think = "<channel|>"
        args.system_prompt_format = "<|turn>system\n{prompt}<turn|>"

        load_sys('sysprompt_tool_gemma.txt')
        load_post('review_post_tool_gemma.txt')
        load_corrections('corrections_tool_gemma.txt')

        # tuned for Gemma 4
        override('temperature', 0.7)
        override('top_p', 0.95)
        override('top_k', 64)
        override('repeat_penalty', 1.05)
        override('repeat_last_n', 3072)

        args.tool_format = 'gemma'

    if args.nothink:
        args.prompt_format = args.prompt_format.replace(args.think, '')

    # use default prompt header/footer if nothing else has been set
    load_post('review_post.txt')
    load_pre('review_pre.txt')

    if args.system_prompt_file is not None:
        log(1, f'\033[32mSystem prompt:\033[0m\t{args.system_prompt_file}\n')
    log(1, f'\033[32mReview header:\033[0m\t{args.review_pre}\n')
    log(1, f'\033[32mReview footer:\033[0m\t{args.review_post}\n')
    if args.corrections is not None:
        log(1, f'\033[32mCorrections:\033[0m\t{args.corrections}\n')

    # process corrections
    if args.corrections is not None:
        try:
            with open(args.corrections, 'r') as f:
                cor = f.read()
            args.corrections = ast.literal_eval(cor)
        except Exception as e:
            sys.stderr.write(f'Failed to load corrections file: {e}\n')
            sys.exit(2)
    else:
        args.corrections = dict()

    if args.semcode_force_macros == True and args.semcode == False:
        log(0, "ERROR: --semcode_force_macros requires --semcode\n")
        sys.exit(7)

    if args.update_tags == True:
        log(1, 'Updating tag file...\n')
        cmd = ['ctags-universal', '--fields=+Sne', '-o',
            os.path.realpath(args.tag_file), '-R', '.']
        try:
            ret = subprocess.run(cmd, cwd=args.repo)
            if ret.returncode != 0:
                sys.stderr.write(f'Update tags: {cmd[0]} failed.\n')
                sys.exit(4)
        except Exception as e:
            sys.stderr.write(f'Could not update tags: {e}\n')
            sys.exit(4)

    if args.update_semcode == True:
        log(1, 'Updating semcode index...\n')
        cmd = ['semcode-index', '-s', args.repo]
        try:
            ret = subprocess.run(cmd, cwd=args.repo)
            if ret.returncode != 0:
                sys.stderr.write(f'Update semcode index: {cmd[0]} failed.\n')
                sys.exit(6)
        except Exception as e:
            sys.stderr.write(f'Could not update semcode index: {e}\n')
            sys.exit(6)

    args.system_prompt = apply_template(args, args.system_prompt)
    
    if args.tools is not None:
        args.tools = args.tools.split(',')

    register_tools(args.tools)
    define_tools(args)

if __name__ == '__main__':
    parser = stdargs()
    parser.add_argument('--related', action='extend', nargs=1, type=str, default=[],
                        help='files to add as additional context')
    parser.add_argument('--related_text', type=str, default=None, help='header for additional context')
    parser.add_argument('--syntax', type=str, default='diff',
                        help='syntax tag to use for input')
    parser.add_argument('--answer_only', action='store_true', help='only write the answer to output file')
    parser.add_argument('input', nargs=1, type=str, help='input file')
    args = parse_with_config(parser)
    apply_format_args(args)

    with open(args.input[0]) as f:
        input = f.read()

    related = []
    for r in args.related:
        with open(r) as f:
            related.append(f.read())

    fp, output = complete(args, input, related, rela_text=args.related_text, input_syntax=args.syntax)

    if output is not None:
        with open(args.out, 'w') as f:
            if args.answer_only:
                f.write(output.split(args.end_think)[-1])
            else:
                f.write(output)
        sys.exit(0)
    else:
        sys.exit(1)
