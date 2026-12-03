"""Owner-only secret files. Profile revisions store opaque references."""
import logging
import os
import re
import secrets
import stat
from contextlib import contextmanager

DIRECTORY = 'review-credentials'
MAX_KEY_BYTES = 4096
REF = re.compile(r'[0-9a-f]{48}\Z')


class CredentialError(ValueError):
    pass


def key_bytes(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_KEY_BYTES
            or any(not 33 <= ord(char) <= 126 for char in value)):
        raise CredentialError('La clave debe contener caracteres imprimibles, sin espacios ni saltos de línea.')
    return value.encode('ascii')


class ReviewCredentials:
    def __init__(self, root):
        self.root = root

    @contextmanager
    def directory(self, *, create=False):
        created = False
        if create:
            try:
                self.root.mkdir(mode=0o700)
                created = True
            except FileExistsError:
                pass
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CredentialError('El almacén de claves de revisión no es privado.')
            if created:
                parent = os.open(self.root.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def file(self, ref):
        if not isinstance(ref, str) or not REF.fullmatch(ref):
            raise CredentialError('Referencia de clave de revisión no válida.')
        with self.directory() as directory:
            fd = os.open(ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or not 1 <= info.st_size <= MAX_KEY_BYTES):
                    raise CredentialError('La clave guardada no está disponible en el almacén privado.')
                yield stream

    def present(self, ref):
        try:
            with self.file(ref):
                return True
        except (OSError, CredentialError):
            return False

    def read(self, ref):
        try:
            with self.file(ref) as stream:
                value = stream.read(MAX_KEY_BYTES + 1).decode('ascii')
                key_bytes(value)
                return value
        except (OSError, UnicodeError, CredentialError):
            raise CredentialError('La clave guardada no está disponible. Vuelve a guardarla desde Ajustes.') from None

    def write(self, value):
        data = key_bytes(value)
        ref = secrets.token_hex(24)
        try:
            with self.directory(create=True) as directory:
                fd = os.open(ref, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.fsync(directory)
                except BaseException:
                    os.unlink(ref, dir_fd=directory)
                    raise
        except OSError:
            raise CredentialError('No se pudo guardar la clave en el almacén privado.') from None
        return ref

    def retire(self, ref):
        if not isinstance(ref, str) or not REF.fullmatch(ref):
            return
        try:
            with self.directory() as directory:
                os.unlink(ref, dir_fd=directory)
                os.fsync(directory)
        except FileNotFoundError:
            pass
        except (OSError, CredentialError):
            logging.getLogger(__name__).warning('No se pudo retirar un archivo de clave desvinculado.')
