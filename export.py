import argparse, datetime, hashlib, json, logging, msvcrt, os, pathlib, shutil, subprocess, sys, time, uuid, xml.etree.ElementTree as ET
import allegro_job, lib_parser, review
SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
AUTO = SCRIPT_DIR.parent if SCRIPT_DIR.parent.name == '_Automation' else SCRIPT_DIR / '_Automation'
ROOT = AUTO.parent if SCRIPT_DIR.parent.name == '_Automation' else SCRIPT_DIR
LIB_SCHEMA_REVISION = 2

def digest(p):
    h = hashlib.sha256()
    with p.open('rb') as f:
        for b in iter(lambda: f.read(1024 * 1024), b''): h.update(b)
    return h.hexdigest()

def write_json(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    q = p.with_name(p.name + '.tmp')
    q.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(q, p)

def invoke(args, cwd, timeout, env=None):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    r = subprocess.run(args, cwd=cwd, shell=False, capture_output=True, text=True, errors='replace',
                       timeout=timeout, env=env, startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW)
    logging.info('command=%r return=%s stdout=%r stderr=%r', args, r.returncode, r.stdout, r.stderr)
    return r

def invoke_ffs(args, cwd, timeout):
    state_dir = AUTO / 'state'
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / 'freefilesync.lock'
    deadline = time.monotonic() + 120
    with open(lock_path, 'a+b') as f:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('等待 FreeFileSync 共享锁超时（120s）')
                time.sleep(1)
        try:
            return invoke(args, cwd, timeout)
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def cleanup_stale_staging(staging_dir, max_age_seconds=3600):
    """Remove abandoned staging directories left behind by interrupted runs."""
    if not staging_dir.is_dir():
        return
    cutoff = time.time() - max_age_seconds
    prefixes = ('review-', 'work-', 'snapshot-', 'pcb-job-')
    for child in staging_dir.iterdir():
        if not child.is_dir() or not child.name.startswith(prefixes):
            continue
        try:
            if child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                logging.info('已清理过期残留临时目录: %s', child.name)
        except OSError:
            pass


def wait_for_stable_sources(lib, review_cfg, wait_seconds=1.5, attempts=3):
    """Ensure watched Cadence source files have stable size/mtime before scanning."""
    if wait_seconds <= 0:
        return
    source_root = lib.parent
    watched_exts = {'.pad', '.dra', '.psm', '.olb', '.dsn', '.opj', '.brd'}

    def snapshot_stats():
        stats = {}
        for sub in ('LIB', 'SCH', 'PCB'):
            folder = source_root / sub
            if not folder.is_dir():
                continue
            for p in folder.rglob('*'):
                if p.is_file() and p.suffix.lower() in watched_exts:
                    try:
                        st = p.stat()
                        stats[p] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        stats[p] = None
        return stats

    prev = snapshot_stats()
    for _ in range(attempts):
        time.sleep(wait_seconds)
        curr = snapshot_stats()
        if curr == prev:
            return
        prev = curr
    raise RuntimeError('导出期间源文件发生变化（稳定性检查未通过）；本轮不发布')

def xml_value(e):
    if len(e):
        out = {}
        for c in e:
            v = xml_value(c)
            if c.tag in out:
                if not isinstance(out[c.tag], list): out[c.tag] = [out[c.tag]]
                out[c.tag].append(v)
            else: out[c.tag] = v
        if e.attrib: out['_attributes'] = e.attrib
        return out
    return e.text.strip() if e.text and e.text.strip() else ''

def render_markdown(data):
    lines = ['# 焊盘参数', '', '原始值来自 raw.pxml；未列出的字段表示 XML 中未定义，不能推断为零或 None。', '', '| XML 路径 | 原始值 |', '|---|---|']
    def walk(x, path):
        if isinstance(x, dict):
            for k,v in x.items(): walk(v, path+'/'+k)
        elif isinstance(x,list):
            for i,v in enumerate(x,1): walk(v, path+'['+str(i)+']')
        else: lines.append('| '+path.replace('|','\\|')+' | '+str(x).replace('|','\\|').replace('\n',' ')+' |')
    walk(data, 'padstack')
    return '\n'.join(lines)+'\n'

def files_scan(lib):
    return {p.relative_to(lib).as_posix(): digest(p) for p in sorted(lib.rglob('*')) if p.is_file() and p.suffix.lower() in ('.pad','.dra')}

def sync_pending(cfg, state, state_file, project_dir):
    pending = state.get('pending')
    if not pending: return True
    if not cfg.get('sync_enabled'):
        logging.warning('云端同步尚未启用；快照 %s 保留待上传', pending['version'])
        return False
    if not pending.get('snapshot_uploaded'):
        r=invoke_ffs([cfg['freefilesync_exe'], cfg['snapshot_batch']], ROOT, cfg['timeout_seconds']*10)
        if r.returncode != 0: logging.error('快照同步失败，退出码 %s',r.returncode); return False
        pending['snapshot_uploaded']=True; write_json(state_file,state)
    latest={'project':cfg['project'],'version':pending['version'],'manifest':'snapshots/'+pending['version']+'/manifest.json','snapshot_uploaded':True}
    write_json(project_dir/'latest.json',latest)
    r=invoke_ffs([cfg['freefilesync_exe'], cfg['latest_batch']], ROOT, cfg['timeout_seconds']*10)
    if r.returncode != 0: logging.error('latest 同步失败，保留待重试'); return False
    state['cloud_version']=pending['version']; state.pop('pending'); write_json(state_file,state)
    logging.info('云端两阶段同步完成: %s',state['cloud_version'])
    return True

def run(cfg, state, state_file, force):
    lib=pathlib.Path(cfg['source_lib']); project_dir=pathlib.Path(cfg.get('output_dir', str(ROOT/cfg['project']))); snapshots=project_dir/'snapshots'; snapshots.mkdir(parents=True,exist_ok=True)
    if not lib.is_dir(): raise RuntimeError('源 LIB 不存在: '+str(lib))
    cleanup_stale_staging(AUTO / 'staging')
    cloud_ready=sync_pending(cfg,state,state_file,project_dir)
    wait_for_stable_sources(lib, cfg.get('review'), wait_seconds=float(cfg.get('stability_wait_seconds', 1.5)))
    current=files_scan(lib); previous=state.get('sources',{}); old_version=state.get('local_version'); old=snapshots/old_version if old_version else None
    project = review.Project(cfg, AUTO, digest, invoke, write_json) if 'review' in cfg else None
    review_items = project.scan() if project else []
    review_sources = [item['inputs'] for item in review_items]
    backoff = dict(state.get('backoff', {}))
    backoff_schedule = tuple(cfg.get('backoff_seconds', [60, 300, 900, 1800]))
    now_ts = datetime.datetime.now().timestamp()

    # Check whether any prior review item is failed/partial/deferred and eligible for retry now.
    retry_needed = False
    if not force and old and old.exists():
        for prev_entry in state.get('entries', []):
            if prev_entry.get('module') not in ('SCH', 'PCB'):
                continue
            st = prev_entry.get('status')
            bkey = '|'.join(str(x or '') for x in (
                prev_entry.get('module'), prev_entry.get('design'),
                prev_entry.get('file_type'), prev_entry.get('source_path')))
            if st == 'deferred':
                formal_brd = lib.parent / str(prev_entry.get('source_path') or '')
                editing, _ = allegro_job.detect_user_allegro_editing(formal_brd)
                if not editing:
                    retry_needed = True
            elif st in ('failed', 'partial') or bkey in backoff:
                binfo = backoff.get(bkey)
                if not binfo or now_ts >= float(binfo.get('next_retry_ts', 0)):
                    retry_needed = True

    if current==previous and review_sources==state.get('review_sources', []) and state.get('lib_revision')==LIB_SCHEMA_REVISION and old and old.exists() and not force and not retry_needed:
        logging.info('源文件未变化（或异常项处于退避/暂缓期），跳过导出'); return
    # Keep the existing pending version until successfully uploaded. A changed source may still be exported locally.
    if state.get('pending') and cfg.get('sync_enabled') and not cloud_ready:
        logging.warning('已有待上传版本，先重试同步，避免覆盖待发布索引'); return
    version=datetime.datetime.now().strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex[:8]
    temp=AUTO/'staging'/('snapshot-'+version); temp.mkdir(parents=True)
    entries=[]; failures=False
    try:
        pads_to_export = []
        dras_to_export = []
        for rel, sha in current.items():
            src=lib/pathlib.PurePosixPath(rel); ext=src.suffix.lower()
            kind = 'padstack' if ext=='.pad' else 'footprint'
            outrel=pathlib.Path('LIB')/(kind+'s')/pathlib.PurePosixPath(rel).with_suffix('')
            out=temp/outrel
            oldentry=next((x for x in state.get('entries',[]) if x.get('source')==rel and x.get('source_sha256')==sha and x.get('status') in ('success','partial') and x.get('lib_revision')==LIB_SCHEMA_REVISION),None)
            if not force and oldentry and old and (old/outrel).is_dir():
                shutil.copytree(old/outrel,out); entry=dict(oldentry); entry['reused']=True; entries.append(entry); continue
            lib_bkey = f'LIB|{pathlib.Path(rel).stem}|{kind}|LIB/{rel}'
            lib_binfo = backoff.get(lib_bkey)
            if not force and lib_binfo and lib_binfo.get('source_sha256') == sha and now_ts < float(lib_binfo.get('next_retry_ts', 0)):
                failures = True
                retry_str = datetime.datetime.fromtimestamp(lib_binfo['next_retry_ts']).astimezone().isoformat(timespec='seconds')
                entries.append({'source':rel,'source_sha256':sha,'status':'failed','error':f"异常退避中（下次重试 {retry_str}）：{lib_binfo.get('last_error','')}",'missing_fields':['全部焊盘数据' if ext=='.pad' else '全部封装数据']})
                continue
            if ext=='.pad':
                pads_to_export.append((rel, sha, src, out, lib_bkey, lib_binfo))
            else:
                dras_to_export.append((rel, sha, src, out, lib_bkey, lib_binfo))

        skill_parsed = {'padstacks': {}, 'footprints': {}, 'errors': {}}
        skill_batch_error = None
        allegro_exe = pathlib.Path(cfg['cadence_exe']).parent / 'allegro.exe'
        pcb_product = cfg.get('review', {}).get('pcb_product', 'Allegro_performance')
        if pads_to_export or dras_to_export:
            libwork = AUTO / 'staging' / ('lib-job-' + uuid.uuid4().hex)
            staged_lib = libwork / 'LIB'
            try:
                # Copy LIB assets needed for padstack/footprint loading without touching source.
                lib_exts = {'.pad', '.dra', '.psm', '.bsm', '.fsm', '.ssm', '.osm'}
                for item in sorted(lib.rglob('*')):
                    if item.is_file() and item.suffix.lower() in lib_exts:
                        rel_item = item.relative_to(lib)
                        dst_item = staged_lib / rel_item
                        dst_item.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, dst_item)
                for rel, sha, src, _, _, _ in pads_to_export + dras_to_export:
                    copied = staged_lib / pathlib.PurePosixPath(rel)
                    if not copied.is_file() or digest(src) != sha or digest(copied) != sha:
                        raise RuntimeError(f'源文件在复制期间变化：{rel}')
                pad_items = [(rel, pathlib.PurePosixPath(rel).stem) for rel, _, _, _, _, _ in pads_to_export]
                dra_items = [(rel, staged_lib / pathlib.PurePosixPath(rel)) for rel, _, _, _, _, _ in dras_to_export]
                out_tsv, batch_pid = allegro_job.export_lib_batch(
                    exe=allegro_exe,
                    product=pcb_product,
                    work=libwork,
                    staged_lib=staged_lib,
                    pad_items=pad_items,
                    dra_items=dra_items,
                    formal_root=lib.parent,
                    skill_source=pathlib.Path(__file__).with_name('lib_export.il'),
                    timeout=max(cfg['timeout_seconds'] * 2, 120),
                )
                logging.info('Allegro LIB 批处理验证通过 pid=%s pads=%d dras=%d', batch_pid, len(pad_items), len(dra_items))
                skill_parsed = lib_parser.parse_lib_export_tsv(out_tsv.read_text(encoding='utf-8', errors='replace'))
            except Exception as exc:
                skill_batch_error = str(exc)
                logging.exception('Allegro LIB 批处理失败')
            finally:
                shutil.rmtree(libwork, ignore_errors=True)

        for rel, sha, src, out, lib_bkey, lib_binfo in pads_to_export:
            work=AUTO/'staging'/('work-'+uuid.uuid4().hex); work.mkdir()
            try:
                if skill_batch_error:
                    raise RuntimeError(f'Allegro SKILL 显式焊盘读取失败：{skill_batch_error}')
                if rel in skill_parsed['errors']:
                    raise RuntimeError(skill_parsed['errors'][rel])
                explicit = skill_parsed['padstacks'].get(rel)
                if explicit is None:
                    raise RuntimeError('Allegro SKILL 未返回该焊盘显式属性')
                stat1=src.stat(); shutil.copy2(src,work/src.name); stat2=src.stat()
                if stat1.st_size!=stat2.st_size or stat1.st_mtime_ns!=stat2.st_mtime_ns or digest(src)!=sha or digest(work/src.name)!=sha: raise RuntimeError('源文件在复制期间变化')
                iso_env, _ = allegro_job.isolated_cadence_env(work)
                p=invoke([cfg['cadence_exe'],'-xo',src.name],work,cfg['timeout_seconds'],env=iso_env)
                lic = allegro_job.check_license_error(p.stdout + '\n' + p.stderr)
                if lic: raise RuntimeError('Cadence 许可证异常: ' + lic)
                pxml=work/(src.stem+'_pad2xml.pxml'); log=work/(src.stem+'_pad2xml.log')
                if p.returncode or not pxml.is_file() or not log.is_file() or 'Done.' not in log.read_text(encoding='utf-8',errors='replace'): raise RuntimeError('PXML 导出或日志检查失败')
                root=ET.parse(pxml).getroot(); node=root.find('padstack')
                if node is None or not node.findtext('padstackname'): raise RuntimeError('PXML 缺少 padstack 信息')
                data=xml_value(node); out.mkdir(parents=True); shutil.copy2(pxml,out/'raw.pxml')
                write_json(out/'parameters.json',{
                    'source':rel,'source_sha256':sha,
                    'mapping':'explicit_fields 来自 Allegro 17.4 SKILL 显式读取（区分 0 与未定义 NULL）；padstack 为 PXML 节点逐项映射',
                    'explicit_fields':explicit,
                    'padstack':data,
                })
                (out/'summary.md').write_text(lib_parser.render_padstack_markdown(data, explicit),encoding='utf-8')
                views = [('t','2DTopView','top.svg'),('s','2DSideView','side.svg'),('f','2DFrontView','front.svg')]
                missing = []
                if not cfg.get('padstack_svg', True):
                    missing = ['top.svg、side.svg、front.svg：本机 17.4 的 -g 调用无输出且超时']
                    views = []
                for flag, suffix, target in views:
                    try:
                        q=invoke([cfg['cadence_exe'],'-g',flag,src.name],work,cfg['timeout_seconds'],env=iso_env); svg=work/(src.name+'.'+suffix+'.svg')
                        if q.returncode or not svg.is_file(): raise RuntimeError('无 SVG')
                        ET.parse(svg); shutil.copy2(svg,out/target)
                    except Exception as e: missing.append(target+': '+str(e)); logging.warning('%s %s',src,e)
                backoff.pop(lib_bkey, None)
                entry={'source':rel,'source_sha256':sha,'status':'partial' if missing else 'success','tool':cfg['cadence_exe'],'arguments':['-xo',src.name],'missing_fields':missing,'reused':False,'export_time':review.now(),'lib_revision':LIB_SCHEMA_REVISION,'explicit_fields_verified':True,'notes':['已通过 Allegro 17.4 SKILL 显式读取并区分 0 与未定义 (NULL)']}
                entries.append(entry)
            except Exception as e:
                failures=True; logging.exception('导出失败: %s',src)
                if out.exists(): shutil.rmtree(out)
                prev_fail = lib_binfo.get('consecutive_failures', 0) if (lib_binfo and lib_binfo.get('source_sha256') == sha) else 0
                fail_count = prev_fail + 1
                delay = backoff_schedule[min(fail_count - 1, len(backoff_schedule) - 1)]
                backoff[lib_bkey] = {'source_sha256': sha, 'consecutive_failures': fail_count, 'next_retry_ts': now_ts + delay, 'last_error': str(e)[:500]}
                entries.append({'source':rel,'source_sha256':sha,'status':'failed','error':str(e),'missing_fields':['全部焊盘数据']})
            finally: shutil.rmtree(work,ignore_errors=True)

        for rel, sha, src, out, lib_bkey, lib_binfo in dras_to_export:
            try:
                if skill_batch_error:
                    raise RuntimeError(f'Allegro SKILL 封装读取失败：{skill_batch_error}')
                if rel in skill_parsed['errors']:
                    raise RuntimeError(skill_parsed['errors'][rel])
                fp = skill_parsed['footprints'].get(rel)
                if fp is None:
                    raise RuntimeError('Allegro SKILL 未返回该封装数据')
                lib_parser.write_footprint_outputs(out, fp, write_json)
                backoff.pop(lib_bkey, None)
                entries.append({
                    'source':rel,'source_sha256':sha,'status':'success',
                    'tool':str(allegro_exe),'arguments':['axlOpenDesign','?mode','wf','?noMru','t'],
                    'missing_fields':[],'reused':False,'export_time':review.now(),
                    'lib_revision':LIB_SCHEMA_REVISION,
                    'notes':[f"{fp['pin_count']} 个引脚，引用焊盘 {len(fp['padstacks_used'])} 种"],
                })
            except Exception as e:
                failures=True; logging.exception('封装导出失败: %s',src)
                if out.exists(): shutil.rmtree(out)
                prev_fail = lib_binfo.get('consecutive_failures', 0) if (lib_binfo and lib_binfo.get('source_sha256') == sha) else 0
                fail_count = prev_fail + 1
                delay = backoff_schedule[min(fail_count - 1, len(backoff_schedule) - 1)]
                backoff[lib_bkey] = {'source_sha256': sha, 'consecutive_failures': fail_count, 'next_retry_ts': now_ts + delay, 'last_error': str(e)[:500]}
                entries.append({'source':rel,'source_sha256':sha,'status':'failed','error':str(e),'missing_fields':['全部封装数据']})
        for entry in entries:
            rel = entry['source']
            kind = 'padstack' if pathlib.Path(rel).suffix.lower() == '.pad' else 'footprint'
            outrel = pathlib.Path('LIB') / (kind + 's') / pathlib.Path(rel).with_suffix('')
            entry.update(module='LIB', design=pathlib.Path(rel).stem, file_type=kind,
                         source_path='LIB/'+rel, export_time=entry.get('export_time'),
                         outputs_sha256=review.output_hashes(temp/outrel, temp, digest))
        if project:
            entries.extend(project.export(review_items, temp, old, state.get('entries', []), force,
                                          backoff=backoff, backoff_schedule=backoff_schedule))
        # Abort if the source changed during the run; next invocation will retry.
        if files_scan(lib)!=current or (project and [item['inputs'] for item in project.scan()] != review_sources):
            raise RuntimeError('导出期间源文件发生变化；本轮不发布')
        outputs={p.relative_to(temp).as_posix():digest(p) for p in temp.rglob('*') if p.is_file()}
        known_limits = [] if cfg.get('padstack_svg', True) else ['本机 SPB 17.4 padstack_editor -g 无 SVG 输出（焊盘参数已通过 Allegro SKILL 显式核对 0 与未定义）']
        manifest={'project':cfg['project'],'version':version,'export_time':review.now(),'cadence_version':cfg['cadence_version'],'source_root':str(lib.parent),'status':'partial' if failures or any(e['status'] not in ('success','not_applicable') for e in entries) else 'success','entries':entries,'outputs_sha256':outputs,'known_limitations':known_limits}
        review.write_summary(temp/'summary.md', cfg['project'], manifest)
        # Include summary in manifest hashes, excluding manifest itself.
        manifest['outputs_sha256']['summary.md']=digest(temp/'summary.md'); write_json(temp/'manifest.json',manifest)
        os.replace(temp,snapshots/version)
        state.update({'local_version':version,'sources':current if not failures else {},'review_sources':review_sources,'lib_revision':LIB_SCHEMA_REVISION,'entries':entries,'backoff':backoff,'pending':{'version':version,'snapshot_uploaded':False}}); write_json(state_file,state)
        logging.info('本地快照已发布 %s 状态 %s',version,manifest['status'])
        sync_pending(cfg,state,state_file,project_dir)
        # Retain cloud version and pending version even if that means temporarily exceeding two.
        protected={state.get('local_version'),state.get('cloud_version'),state.get('pending',{}).get('version')}
        allvers=sorted((p for p in snapshots.iterdir() if p.is_dir()),key=lambda p:p.name,reverse=True)
        protected.update(p.name for p in allvers[:2])
        for p in allvers:
            if p.name not in protected: shutil.rmtree(p)
    finally:
        if temp.exists(): shutil.rmtree(temp,ignore_errors=True)

def main():
    global ROOT, AUTO
    parser=argparse.ArgumentParser(); parser.add_argument('--config',default=str(SCRIPT_DIR/'config.json')); parser.add_argument('--force',action='store_true'); parser.add_argument('--sync-handoff',action='store_true'); args=parser.parse_args()
    cfg_path = pathlib.Path(args.config)
    if not cfg_path.is_file():
        raise FileNotFoundError(f'配置文件不存在：{cfg_path}（请先复制 config.example.json 为 config.json 并填写本机路径）')
    cfg=json.loads(cfg_path.read_text(encoding='utf-8-sig'))
    if cfg.get('sync_root'):
        ROOT = pathlib.Path(cfg['sync_root'])
    if cfg.get('automation_dir'):
        AUTO = pathlib.Path(cfg['automation_dir'])
    (AUTO/'logs').mkdir(parents=True,exist_ok=True); (AUTO/'state').mkdir(parents=True,exist_ok=True)
    logging.basicConfig(filename=AUTO/'logs'/(cfg['project']+'.log'),level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',encoding='utf-8')
    state_file=AUTO/'state'/(cfg['project']+'.json'); lock=open(AUTO/'state'/(cfg['project']+'.lock'),'a+b')
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError: logging.info('已有任务运行，跳过'); return
    try:
        state=json.loads(state_file.read_text(encoding='utf-8')) if state_file.exists() else {}
        if args.sync_handoff:
            result = invoke_ffs([cfg['freefilesync_exe'], cfg['snapshot_batch']], ROOT, cfg['timeout_seconds']*10)
            if result.returncode:
                raise RuntimeError(f'交接文档同步失败，退出码 {result.returncode}')
            return
        for attempt in range(2):
            try: run(cfg,state,state_file,args.force); break
            except RuntimeError as e:
                if '导出期间源文件发生变化' in str(e) and attempt==0: logging.warning('%s，重试',e); time.sleep(2); continue
                raise
    except Exception: logging.exception('任务失败'); raise
    finally: lock.seek(0); msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1); lock.close()
if __name__=='__main__': main()
