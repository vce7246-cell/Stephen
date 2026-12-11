"""Byte-preserving UTF-8 source patches; no runtime or database dependencies."""
import argparse
import difflib
import hashlib
from pathlib import Path, PurePosixPath


def file_patch(name, before, after):
    """Retain real source EOLs, mark unterminated lines, never translate on write."""
    path=PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or '\\' in name or ':' in name:
        raise ValueError('relative POSIX source path required')
    if before==after:return b''
    def blob(data):
        return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest() if data is not None else '0'*40
    text=[f'diff --git a/{name} b/{name}\n']
    if before is None:text.append('new file mode 100644\n')
    if after is None:text.append('deleted file mode 100644\n')
    text.append(f'index {blob(before)}..{blob(after)}'+(' 100644' if before is not None and after is not None else '')+'\n')
    old=before.decode('utf-8').splitlines(keepends=True) if before is not None else []
    new=after.decode('utf-8').splitlines(keepends=True) if after is not None else []
    for line in difflib.unified_diff(old,new,fromfile='a/'+name if before is not None else '/dev/null',
                                    tofile='b/'+name if after is not None else '/dev/null'):
        text.append(line)
        if not line.endswith('\n'):text.append('\n\\ No newline at end of file\n')
    return ''.join(text).encode('utf-8')


def tree_patch(before, after, names):
    parts=[]
    for name in sorted(set(names)):
        old,new=Path(before)/name,Path(after)/name
        parts.append(file_patch(name,old.read_bytes() if old.is_file() else None,
                               new.read_bytes() if new.is_file() else None))
    return b''.join(parts)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before',type=Path,required=True)
    parser.add_argument('--after',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('files',nargs='+')
    args=parser.parse_args()
    patch=tree_patch(args.before,args.after,args.files)
    with args.output.open('xb') as file:file.write(patch)


if __name__=='__main__':main()
