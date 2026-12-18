# Software License Agreement (BSD License)
#
# Copyright (c) 2016, Clearpath Robotics
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
#
#  * Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
#  * Redistributions in binary form must reproduce the above
#    copyright notice, this list of conditions and the following
#    disclaimer in the documentation and/or other materials provided
#    with the distribution.
#  * Neither the name of Open Source Robotics Foundation, Inc. nor
#    the names of its contributors may be used to endorse or promote
#    products derived from this software without specific prior
#    written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS
# FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
# COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT,
# INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
# BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
# LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN
# ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import queue
import subprocess
import sys
import threading
import time

from .common import redact_credentials_in_text, sanitize_url_for_trace
from .vcs import get_git_timeout, non_interactive_git_env, normalize_git_url

CONCURRENT_DEFAULT = 16


def freeze_distribution_sources(dist, release_version=False, release_tag=False,
                                concurrent_ops=CONCURRENT_DEFAULT, quiet=False):
    # Populate this queue with tuples of repositories instances to be updated,
    # so that this work can be spread across multiple threads.
    work_queue = queue.Queue()
    for repo_name, repo in dist.repositories.items():
        # Only manipulate distribution entries with a source repo listed.
        if repo.source_repository:
            # Decide which git ref string we'll be using as the replacement match.
            if repo.release_repository and (release_version or release_tag):
                version = repo.release_repository.version.split('-')[0]
            else:
                version = repo.source_repository.version
            work_queue.put((repo.source_repository, version, release_tag))

    total_items = work_queue.qsize()

    for i in range(concurrent_ops):
        threading.Thread(target=_worker, args=[work_queue]).start()

    # Wait until the threads have done all the work and exited.
    while not work_queue.empty():
        time.sleep(0.1)
        if not quiet:
            sys.stdout.write("Updating source repo versions (%d/%d)   \r" %
                             (total_items - work_queue.qsize(), total_items))
            sys.stdout.flush()
    work_queue.join()

    # Clear past the updating line.
    if not quiet:
        print("")


# Get the repo commit information
def _get_repo_info(url, retry=2, retry_period=1, timeout=None):
    normalized_url = normalize_git_url(url)
    if not isinstance(normalized_url, str) or not normalized_url or normalized_url.lstrip().startswith('-'):
        raise ValueError('Invalid git repository URL: %r' % (sanitize_url_for_trace(url),))
    cmd = ['git', 'ls-remote', '--', normalized_url]
    effective_timeout = get_git_timeout('ls-remote') if timeout is None else (timeout if timeout > 0 else None)
    try:
        return subprocess.check_output(
            cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
            env=non_interactive_git_env(), timeout=effective_timeout).decode().splitlines()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        if not retry:
            raise
        reason = 'Timed out' if isinstance(err, subprocess.TimeoutExpired) else 'Non-zero return code'
        safe_cmd = ' '.join(sanitize_url_for_trace(a) for a in cmd)
        print('  %s for: %s, retrying in %f seconds' %
              (reason, safe_cmd, retry_period), file=sys.stderr)
        # brief delay incase its an intermittent issue with infrastructure
        time.sleep(retry_period)
        return _get_repo_info(url, retry=retry - 1, retry_period=retry_period * 2, timeout=timeout)


def _worker(work_queue):
    while True:
        try:
            source_repo, freeze_version, freeze_to_tag = work_queue.get(block=False)
            ls_remote_lines = _get_repo_info(source_repo.url)
            for line in ls_remote_lines:
                if '\t' not in line:
                    continue
                hash, ref = line.split('\t', 1)
                if freeze_to_tag and ref == 'refs/tags/%s' % freeze_version:
                    source_repo.version = ref.split('refs/tags/')[1]
                    break
                elif ref in ('refs/heads/%s' % freeze_version, 'refs/tags/%s' % freeze_version):
                    source_repo.version = hash
                    break

            work_queue.task_done()

        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
            stderr = e.stderr.decode('utf-8', errors='replace').rstrip() if getattr(e, 'stderr', None) else ''
            error_msg = redact_credentials_in_text('%s: %s' % (e, stderr) if stderr else str(e))
            print("No information could be retrieved for repo %s with error: %s" %
                  (sanitize_url_for_trace(source_repo.url), error_msg), file=sys.stderr)
            work_queue.task_done()

        except queue.Empty:
            break
