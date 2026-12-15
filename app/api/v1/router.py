from fastapi import APIRouter

from app.api.v1 import auth, beneficiaries, split_rules, wallets

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(wallets.router)
api_router.include_router(beneficiaries.router)
api_router.include_router(split_rules.router)
