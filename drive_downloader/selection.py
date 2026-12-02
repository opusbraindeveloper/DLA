"""Durable selection and bounded browsing of the indexed manifest.

Browse filters apply to direct files. Child folders remain visible for navigation;
their counts describe all live descendants, independently of those filters.
"""


from .errors import AppError


LIVE = "retired=0 AND source_status<>'missing'"
SUPPORTED = LIVE + " AND source_status<>'unsupported'"


def _folder_path(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise AppError('folder_invalid')
    if value and (any(p in ('', '.', '..') for p in value.split('/'))
                  or '\\' in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise AppError('folder_invalid')
    return value


def _filters(search, extension):
    if not isinstance(search, str) or len(search) > 200 or '\x00' in search:
        raise AppError('search_invalid')
    if (not isinstance(extension, str) or len(extension) > 32
            or any(ch in extension for ch in '/\\\x00')
            or any(ord(ch) < 32 for ch in extension)):
        raise AppError('extension_invalid')
    extension = extension.lower()
    if extension and not extension.startswith('.'):
        extension = '.' + extension
    return search, extension


def _scope(folder, column='path'):
    if not folder:
        return '1', []
    # Slash and zero are adjacent under SQLite's binary text ordering.
    return f'{column}>=? AND {column}<?', [folder + '/', folder + '0']


def _filter_sql(search, extension, column='path'):
    sql, args = '', []
    if search:
        sql += f' AND instr(lower({column}),lower(?))>0'
        args.append(search)
    if extension:
        sql += f' AND substr(lower({column}),-length(?))=?'
        args.extend((extension, extension))
    return sql, args


def inherited_selection(c, job_id, path):
    """Return the deepest literal, case-sensitive mapped folder rule."""
    row = c.execute('''SELECT selected FROM selection_rules WHERE job_id=?
        AND (path='' OR path=? OR substr(?,1,length(path)+1)=path||'/')
        ORDER BY length(path) DESC LIMIT 1''', (job_id, path, path)).fetchone()
    return bool(row['selected']) if row else True


class Selection:
    inherited_selection = staticmethod(inherited_selection)

    def _selection_editable(self, job):
        return bool(job['index_complete'] and job['state'] not in ('running', 'indexing', 'checking')
                    and job['id'] not in self.indexing and job['id'] not in self.checking
                    and not any(a['job_id'] == job['id'] for a in self.active.values()))

    @staticmethod
    def _selection_job(c, job_id):
        row = c.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise AppError('project_not_found')
        return dict(row)

    @staticmethod
    def _selection_folder(c, job, folder):
        if folder and c.execute('SELECT 1 FROM folders WHERE job_id=? AND path=? AND seen_revision=?',
                                (job['id'], folder, job['revision'])).fetchone() is None:
            raise AppError('folder_not_found')

    def _selection_summary(self, c, job):
        row = dict(c.execute(f'''SELECT count(*) total_files,
            coalesce(sum(source_status='unsupported'),0) unsupported_files,
            coalesce(sum(source_status<>'unsupported'),0) supported_files,
            coalesce(sum(CASE WHEN source_status<>'unsupported' AND selected=1 THEN 1 ELSE 0 END),0) selected_files,
            coalesce(sum(size),0) known_total_bytes,
            coalesce(sum(size IS NULL),0) unknown_files,
            coalesce(sum(CASE WHEN selected=1 AND source_status<>'unsupported' THEN coalesce(size,0) ELSE 0 END),0) selected_known_bytes,
            coalesce(sum(CASE WHEN selected=1 AND source_status<>'unsupported' AND size IS NULL THEN 1 ELSE 0 END),0) selected_unknown_files
            FROM files WHERE job_id=? AND {LIVE}''', (job['id'],)).fetchone())
        row.update(job_id=job['id'], excluded_files=row['supported_files'] - row['selected_files'],
                   index_complete=bool(job['index_complete']), editable=self._selection_editable(job))
        row.update(total_count=row['total_files'], selected_count=row['selected_files'],
                   selected_supported_count=row['selected_files'],
                   selected_unknown_count=row['selected_unknown_files'])
        return row

    def get_selection(self, job_id):
        with self.guard, self.db.mutex:
            c = self.db.conn
            return self._selection_summary(c, self._selection_job(c, job_id))

    def set_selection(self, job_id, data):
        if not isinstance(data, dict) or type(data.get('selected')) is not bool:
            raise AppError('selection_boolean_required')
        by_files = 'file_ids' in data
        expected = {'selected', 'file_ids'} if by_files else {'selected', 'folder', 'search', 'extension'}
        if set(data) - expected or (not by_files and 'folder' not in data):
            raise AppError('selection_invalid')
        selected = int(data['selected'])
        if by_files:
            ids = data['file_ids']
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 200
                    or any(type(value) is not int or value < 1 for value in ids)
                    or len(set(ids)) != len(ids)):
                raise AppError('selection_file_ids_invalid')
        else:
            folder = _folder_path(data['folder'])
            search, extension = _filters(data.get('search', ''), data.get('extension', ''))
        with self.guard, self.db.transaction() as c:
            job = self._selection_job(c, job_id)
            if not self._selection_editable(job):
                raise AppError('selection_busy')
            rule_persisted = False
            if by_files:
                placeholders = ','.join('?' for _ in ids)
                where, args = f'job_id=? AND {SUPPORTED} AND id IN ({placeholders})', [job_id, *ids]
                count = c.execute('SELECT count(*) FROM files WHERE ' + where, args).fetchone()[0]
                if count != len(ids):
                    raise AppError('selection_files_unavailable')
                scope = 'files'
            else:
                self._selection_folder(c, job, folder)
                path_where, path_args = _scope(folder)
                filter_where, filter_args = _filter_sql(search, extension)
                where, args = f'job_id=? AND {SUPPORTED} AND {path_where}' + filter_where, [job_id, *path_args, *filter_args]
                scope = 'filtered' if search or extension else 'folder'
                if scope == 'folder':
                    # Binary prefix bounds keep %, _ and case literal.
                    descendant_where, descendant_args = _scope(folder)
                    c.execute('DELETE FROM selection_rules WHERE job_id=? AND (' + descendant_where + ' OR path=?)',
                              [job_id, *descendant_args, folder])
                    c.execute('INSERT INTO selection_rules(job_id,path,selected) VALUES(?,?,?)', (job_id, folder, selected))
                    rule_persisted = True
            changed = c.execute('UPDATE files SET selected=? WHERE ' + where + ' AND selected<>?',
                                [selected, *args, selected]).rowcount
            if selected and job['state'] == 'completed' and c.execute(
                    f"SELECT 1 FROM files WHERE job_id=? AND {SUPPORTED} AND selected=1 AND state='pending' LIMIT 1",
                    (job_id,)).fetchone():
                c.execute("UPDATE jobs SET state='ready' WHERE id=?", (job_id,))
                job['state'] = 'ready'
            result = self._selection_summary(c, job)
            result.update(changed_files=changed, rule_persisted=rule_persisted, scope=scope)
            return result

    def browse_tree(self, job_id, folder='', offset=0, limit=100, search='', extension='', sort='name'):
        folder = _folder_path(folder)
        search, extension = _filters(search, extension)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise AppError('invalid_pagination')
        if sort not in ('name', 'size'):
            raise AppError('sort_invalid')
        with self.guard, self.db.mutex:
            c = self.db.conn
            job = self._selection_job(c, job_id)
            self._selection_folder(c, job, folder)
            path_where, path_args = _scope(folder)
            prefix_length = len(folder) + 1 if folder else 0
            filters, filter_args = _filter_sql(search, extension, 'path')
            # Count and page the same materialized children, so a page request
            # groups descendant files once. Project only fields used by the tree.
            cte = f'''WITH live AS (
                SELECT id,path,selected,size,state,source_status,substr(path,?) rel
                FROM files WHERE job_id=? AND {LIVE} AND {path_where}
            ), stats AS (
                SELECT substr(rel,1,instr(rel,'/')-1) child,
                    count(*) total_count,
                    sum(source_status<>'unsupported') supported_count,
                    sum(source_status<>'unsupported' AND selected=1) selected_count,
                    sum(source_status='unsupported') unsupported_count,
                    sum(CASE WHEN source_status<>'unsupported' AND selected=1 THEN coalesce(size,0) ELSE 0 END) selected_known_bytes,
                    sum(source_status<>'unsupported' AND selected=1 AND size IS NULL) selected_unknown_count,
                    CASE WHEN sum(size IS NULL)>0 THEN NULL ELSE coalesce(sum(size),0) END size
                FROM live WHERE instr(rel,'/')>0 GROUP BY child
            ), children AS (
                SELECT 'folder' kind,f.path id,f.path path,substr(f.path,?) name,
                    CASE WHEN coalesce(s.supported_count,0)=0 THEN NULL
                         WHEN s.selected_count=0 THEN 0 WHEN s.selected_count=s.supported_count THEN 1 ELSE NULL END selected,
                    CASE WHEN s.child IS NULL THEN 0 ELSE s.size END size,
                    f.state state,coalesce(s.supported_count,0)>0 selectable,
                    coalesce(s.total_count,0) total_count,coalesce(s.selected_count,0) selected_count,
                    coalesce(s.unsupported_count,0) unsupported_count,
                    coalesce(s.selected_known_bytes,0) selected_known_bytes,
                    coalesce(s.selected_unknown_count,0) selected_unknown_count
                FROM folders f LEFT JOIN stats s ON s.child=substr(f.path,?)
                WHERE f.job_id=? AND f.seen_revision=? AND f.path<>? AND {path_where.replace('path', 'f.path')}
                    AND instr(substr(f.path,?),'/')=0
                UNION ALL
                SELECT 'file',id,path,rel,selected,size,state,source_status<>'unsupported',
                    1,CASE WHEN source_status<>'unsupported' AND selected=1 THEN 1 ELSE 0 END,
                    source_status='unsupported',
                    CASE WHEN source_status<>'unsupported' AND selected=1 THEN coalesce(size,0) ELSE 0 END,
                    source_status<>'unsupported' AND selected=1 AND size IS NULL
                FROM live WHERE instr(rel,'/')=0{filters}
            )'''
            args = [prefix_length + 1, job_id, *path_args, prefix_length + 1, prefix_length + 1,
                    job_id, job['revision'], folder, *path_args, prefix_length + 1, *filter_args]
            ordering = "kind='file'," + ('size IS NULL,size DESC,' if sort == 'size' else '') + 'lower(name),name,path'
            rows = c.execute(cte + f''',
                page AS (SELECT * FROM children ORDER BY {ordering} LIMIT ? OFFSET ?),
                tally AS (SELECT count(*) AS total FROM children)
                SELECT page.*,tally.total FROM tally LEFT JOIN page ON 1 ORDER BY {ordering}
                ''', [*args, limit, offset]).fetchall()
            total = rows[0]['total']
            items = [dict(row) for row in rows if row['kind'] is not None]
            summary = self._selection_summary(c, job)
            for item in items:
                del item['total']
                if item['kind'] == 'folder' and item['total_count'] == item['unsupported_count']:
                    item['selected'] = inherited_selection(c, job_id, item['path'])
                item['selected'] = bool(item['selected']) if item['selected'] is not None else None
                item['selectable'] = (item['kind'] == 'folder' or bool(item['selectable'])) and summary['editable']
            return dict(items=items, total=total, offset=offset, limit=limit, folder=folder,
                        summary=summary)
