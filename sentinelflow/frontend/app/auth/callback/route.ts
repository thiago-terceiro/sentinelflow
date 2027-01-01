import { NextRequest, NextResponse } from "next/server.js";

import { resolveRequestOrigin } from "../../../lib/testAuth.ts";

export const GET = async (request: NextRequest): Promise<NextResponse> => {
  const origin = resolveRequestOrigin(request.headers, request.nextUrl.origin);
  const destination = new URL("/login", origin);
  destination.searchParams.set("error", "oidc_disabled");
  return NextResponse.redirect(destination);
};

export const POST = GET;
