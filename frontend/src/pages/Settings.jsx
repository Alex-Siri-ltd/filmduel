import AccountSettings from "../components/AccountSettings";

export default function Settings() {
  return (
    <div className="min-h-screen bg-[#0F0E0D] p-6 md:p-12 pb-32">
      <h1 className="font-headline font-black text-4xl tracking-tighter text-primary-container mb-8 uppercase">
        Settings
      </h1>
      <div className="max-w-md">
        <AccountSettings />
      </div>
    </div>
  );
}
