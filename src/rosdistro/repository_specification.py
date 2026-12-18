# Software License Agreement (BSD License)
#
# Copyright (c) 2013, Open Source Robotics Foundation, Inc.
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

import re
import threading
import time

from .common import sanitize_url_for_trace
from .rate_limiter import HostRateLimitError, extract_host, run_git_with_backoff
from .vcs import Git, is_permanent_git_error, normalize_git_url


class RepositorySpecification(object):
    # Match groups are server and path on server.
    VCS_REGEX = re.compile(r'(?:https?:\/\/|ssh:\/\/|git:\/\/|git@)((?:[a-fA-F0-9]{40}@)?[\w.-]+)[:/]([\w./-]*?)(?:\.git)?$')

    def __init__(self, name, data):
        self.name = name
        self.type = data.get('type', 'git')
        assert 'url' in data and data['url'], "Repository '%s' lacks required URL information" % name
        self.url = data['url']
        self.version = data.get('version', None)
        self._remote_refs = None
        self._remote_refs_error = None
        self._verified_remote_tags = set()
        self._lock = threading.RLock()

        # for backward compatibility only
        self.status = None
        self.status_description = None

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop('_lock', None)
        state.pop('_prefetched_tag_files', None)
        state.pop('_remote_refs_error', None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.__dict__.setdefault('_verified_remote_tags', set())
        self.__dict__.setdefault('_remote_refs_error', None)
        self._lock = threading.RLock()

    def get_data(self):
        return self._get_data()

    def get_url_parts(self):
        """ Returns a tuple for the server and path, eg ('github.com', 'ros/catkin') """
        match = self.VCS_REGEX.match(self.url)
        if not match:
            raise RuntimeError('VCS url "%s" does not match expected format.' % self.url)
        return match.groups()

    def record_verified_remote_tag(self, tag):
        """Record *tag* as verified on the remote repository (e.g. via batched GraphQL)."""
        if tag:
            with self._lock:
                self._verified_remote_tags.add(tag)

    def has_remote_tag(self, tag):
        with self._lock:
            if tag in self._verified_remote_tags:
                return True
        return tag in self.remote_tags

    @property
    def remote_refs(self):
        with self._lock:
            if self._remote_refs is None:
                if self._remote_refs_error is not None:
                    raise RuntimeError(self._remote_refs_error)
                clone_url = normalize_git_url(self.url)
                result = run_git_with_backoff(
                    lambda: Git().command('ls-remote', clone_url),
                    self.url,
                    sleep_fn=time.sleep,
                )
                if result['returncode'] != 0:
                    safe_url = sanitize_url_for_trace(self.url)
                    error_msg = 'Could not git ls-remote repository "%s"' % safe_url
                    if result.get('error'):
                        error_msg += ': %s' % result['error']
                    if result.get('rate_limited'):
                        raise HostRateLimitError(extract_host(self.url) or safe_url, 0.0, reason=error_msg)
                    if is_permanent_git_error(result.get('error')):
                        self._remote_refs_error = error_msg
                    raise RuntimeError(error_msg)
                refs = {}
                for row in result['output'].strip().splitlines():
                    if '\t' not in row:
                        continue
                    sha, name = row.split('\t', 1)
                    refs[name] = sha
                self._remote_refs = refs
            return self._remote_refs

    @property
    def remote_tags(self):
        result = {}
        for name, sha in self.remote_refs.items():
            if name.startswith('refs/tags/'):
                result[name.split('refs/tags/')[1]] = sha
        return result

    def _get_data(self, skip_git_type=False):
        data = {}
        if self.type != 'git' or not skip_git_type:
            data['type'] = str(self.type)
        data['url'] = str(self.url)
        if self.version is not None:
            data['version'] = self.version
        return data
