"""ORM 선언 베이스 — DeclarativeBase 하나만 둔다.

여기에 엔진이나 설정을 두지 않는 이유: Alembic(env.py)과 테스트는 테이블 정의
(Base.metadata)만 필요하다. 엔진이 같은 모듈에 있으면 metadata만 읽으려 해도
Settings를 로드하고 엔진 객체까지 만들게 된다. 연결에 관한 것은 app/db/session.py에 있다.
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """모든 ORM 모델의 베이스. Alembic은 이 metadata를 대상으로 마이그레이션을 생성한다."""
