# Software License Agreement (BSD License)
#
# Copyright (c) 2026, Open Source Robotics Foundation, Inc.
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

"""Built-in scanner for repository-root documentation metadata (``contributing``, ``readme``)."""

from rosdistro import logger
from rosdistro.cache_profiler import sanitize_url_for_trace
from rosdistro.fetch_reporter import report_instant_sub_fetch, report_sub_fetch
from rosdistro.resource_scanners.base import ResourceSpec, SourceResourceScanner


ROOT_DOC_CANDIDATES = {
    'contributing': ('CONTRIBUTING.md', 'CONTRIBUTING.rst'),
    'readme': ('README.md', 'README.rst'),
}

ROOT_DOC_FILENAME_MAP = {
    'contributing': 'contributing_filename',
    'readme': 'readme_filename',
}


class RepoDocResourceScanner(SourceResourceScanner):
    """Scans repository root files for ``CONTRIBUTING.*`` and ``README.*`` documents."""

    name = 'repo_docs'
    doc_candidates = ROOT_DOC_CANDIDATES
    filename_keys = ROOT_DOC_FILENAME_MAP
    resources = (
        ResourceSpec(
            name='contributing',
            scope='repository',
            value_kind='text',
            supports_max_lines=True,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            companion_keys=('contributing_filename',),
            description='Contents of the repository root CONTRIBUTING document',
        ),
        ResourceSpec(
            name='readme',
            scope='repository',
            value_kind='text',
            supports_max_lines=True,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            companion_keys=('readme_filename',),
            description='Contents of the repository root README document',
        ),
    )

    def extract_repository(self, ctx, requested_resources, state):
        metadata = {}
        for meta_key in requested_resources:
            candidates = self.doc_candidates.get(meta_key, ())
            if not candidates:
                continue
            matching_candidates = [c for c in candidates if c in ctx.root_files]
            if not matching_candidates:
                report_instant_sub_fetch(
                    '%s:metadata:%s' % (ctx.label, meta_key),
                    ctx.repo.name,
                    ctx.provider_name,
                    status='not_found',
                    detail='not_in_tree',
                )
                continue
            with report_sub_fetch(
                '%s:metadata:%s' % (ctx.label, meta_key),
                ctx.repo.name,
                ctx.provider_name,
            ) as sub_ctx:
                found_doc = False
                had_error = False
                for candidate in matching_candidates:
                    try:
                        doc_contents = ctx.session.read_file(candidate)
                    except UnicodeDecodeError as e:
                        logger.debug(
                            'Skipping non-UTF-8 root %s "%s" in %s: %s'
                            % (meta_key, candidate, sanitize_url_for_trace(ctx.repo.url), e)
                        )
                        had_error = True
                        continue
                    except Exception:
                        sub_ctx.status = 'failed'
                        raise
                    if doc_contents is None:
                        continue
                    metadata[meta_key] = doc_contents
                    filename_key = self.filename_keys.get(meta_key)
                    if filename_key:
                        metadata[filename_key] = candidate
                    found_doc = True
                    break
                if not found_doc:
                    sub_ctx.status = 'failed' if had_error else 'not_found'
        return metadata
