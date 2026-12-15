from fastapi import APIRouter

from app.api.v1 import (
    auth,
    beneficiaries,
    collection,
    internal,
    kyc,
    pay_cycles,
    split_rules,
    wallets,
    webhooks,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(kyc.router)
api_router.include_router(wallets.router)
api_router.include_router(collection.router)
api_router.include_router(beneficiaries.router)
api_router.include_router(split_rules.router)
api_router.include_router(pay_cycles.router)
api_router.include_router(webhooks.router)
api_router.include_router(internal.router)
